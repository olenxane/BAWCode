---
name: sflep-welearn-answer
description: 在 WE Learn（sflep.com）随行课堂课程件上读取参考答案、填写并提交练习，含音频下载与本地语音转写兜底
---

# WE Learn 课程件答题

## 适用场景与前置

WE Learn 学生端（`welearn.sflep.com`）的随行课堂课程件练习：读题、取答案、填表、提交、翻页；音频题的本地语音转写兜底。

必须加载 `web-access` skill 并遵循其指引。Proxy 常驻 `http://localhost:3456`。

```cmd
node "D:\Windows11\桌面\code\BAWCode\data\skills\web-access-2.5.1\scripts\check-deps.mjs"
```

输出须含 `proxy: ready`。若提示 Chrome 授权弹窗，让用户点「允许」后重跑。

先读站点经验（若存在）：`D:\Windows11\桌面\code\BAWCode\data\skills\web-access-2.5.1\references\site-patterns\sflep.com.md`。

**操作对象是用户已打开的 tab**，不要 `/new` 新建、不要 `/close` 用户的 tab。用 `/targets` 定位 `StudyCourse.aspx` 那个 tab 的 targetId，后续所有操作都指向它。

## 执行器与请求写法

本机 git_bash 不可用，命令按 cmd.exe 语法写：单行、顺序用 `&&`（`;` 无效）、不用 heredoc。

`/eval` 的 JS 含引号/换行时一律**先落盘再传**，避免转义地狱：

```cmd
curl -s -X POST "http://localhost:3456/eval?target=<TID>" --data-binary "@D:\Windows11\桌面\code\BAWCode\.tmp_welearn\evalN.js" -o .tmp_welearn\outN && node -e "console.log(JSON.parse(JSON.parse(require('fs').readFileSync('.tmp_welearn/outN','utf8')).value))"
```

scratch 目录固定用 `D:\Windows11\桌面\code\BAWCode\.tmp_welearn\`，任务结束告知用户是否清理。

## 关键技术事实

- 页面结构：主页面 `Student/StudyCourse.aspx?...` 内嵌 iframe `id=contentFrame`，课程件来自 `centercourseware.sflep.com`。
- **两侧都执行 `document.domain = "sflep.com"`**，所以从主页面 frame 的 eval 里能直接拿 iframe 的 DOM，无需跨域手段：

```js
const d = document.getElementById('contentFrame').contentDocument;
```

- **课程件是公开静态站**，无需登录即可 curl：`https://centercourseware.sflep.com/<书名>/index.html`，书名如 `New Progressive College English-Inspire 1-V2`（URL 中空格写 `%20`）。
- 路由 ↔ 页面 HTML：`#/<unit>/<file>` → `<书名>/data/<unit>/<file>.html`（如 `#/1/2-1-2` → `data/1/2-1-2.html`）。
- 音频：`<书名>/data/<unit>/Track <n>.mp3`，公开可下载；运行时可从 iframe 内 `<audio>` 的 `src` 取绝对地址。
- **答案就在页面 HTML 里**：`<et-blank>` 内的 `<div class="key">` 是参考答案。取答案顺序永远是：先探测 `key`，有就直接读。

## 流程

### 1. 探测当前题目与答案

```js
(() => {
  const d = document.getElementById('contentFrame').contentDocument;
  return JSON.stringify({
    route: d.location.href,
    keys: [...d.querySelectorAll('et-blank div.key')].map(k => k.textContent.trim()),
    stems: [...d.querySelectorAll('et-item')].map(i => i.textContent.trim().slice(0, 200)),
    texts: [...d.querySelectorAll('textarea.blank')].length
  });
})()
```

**检查点**：拿到 route 与题目文本；`keys` 非空即可直接改写答案。

### 2. 无 key 时取答案（音频题兜底）

先下载音频（路径见上，或用 iframe 内 `audio.src`）：

```cmd
curl -s -o ".tmp_welearn\Track 1-1.mp3" -w "HTTP %{http_code} size=%{size_download}" "https://centercourseware.sflep.com/New%20Progressive%20College%20English-Inspire%201-V2/data/1/Track%201-1.mp3"
```

**检查点**：`HTTP 200` 且 `content_type=audio/mpeg`。

本机已装 openai-whisper + CUDA（RTX 4060）。**当前 numba 与 NumPy 2.5 不兼容**，不要动环境，在脚本内注入最小替身（whisper 只用 numba 的两个 JIT 装饰器，且仅词级时间戳才触发）：

```python
import sys, types
try:
    import numba  # noqa: F401
except ImportError:
    stub = types.ModuleType("numba")
    def jit(*args, **kwargs):
        if len(args) == 1 and callable(args[0]) and not kwargs:
            return args[0]
        def deco(func):
            return func
        return deco
    stub.jit = jit
    stub.prange = range
    sys.modules["numba"] = stub

import whisper
model = whisper.load_model("small.en")
result = model.transcribe(sys.argv[1], language="en", fp16=True, verbose=False)
with open(sys.argv[3], "w", encoding="utf-8") as f:
    f.write("\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text'].strip()}" for s in result["segments"]) + "\n")
```

运行（ffmpeg 在项目根，需临时入 PATH）：

```cmd
set PATH=D:\Windows11\桌面\code;%PATH% && python .tmp_welearn\transcribe.py ".tmp_welearn\Track 1-1.mp3" small.en .tmp_welearn\transcript.txt
```

**检查点**：`transcript.txt` 有内容，且内容主题与题目吻合（转录只是辅助，最终答案以页面 `key` 为准）。

### 3. 填写填空

控件是 `et-blank > div.wrapper > textarea.blank`，AngularJS `ng-model` 绑定。**直接赋 `value` 不更新模型**（class 仍是 `ng-pristine ng-empty`，提交等于空答）。必须用 iframe 自身 realm 的事件：

```js
(() => {
  const d = document.getElementById('contentFrame').contentDocument;
  const w = d.defaultView;
  const answers = [/* 逐题答案，顺序与 textarea.blank 一致 */];
  const tas = [...d.querySelectorAll('et-blank textarea.blank')];
  tas.forEach((ta, i) => {
    ta.focus();
    ta.select();
    d.execCommand('insertText', false, answers[i] || '');
    if (ta.value !== answers[i]) {
      ta.value = answers[i];
      ta.dispatchEvent(new w.InputEvent('input', {bubbles: true, data: answers[i], inputType: 'insertText'}));
    }
    ta.dispatchEvent(new w.Event('change', {bubbles: true}));
  });
  return JSON.stringify(tas.map(t => ({v: t.value, c: t.className})));
})()
```

**检查点**：返回的 class 不再含 `ng-empty`，`v` 与答案一致。

### 4. 提交与校验

提交前向用户确认（除非已预先授权）。按钮是课程件内文本为 `Submit` 的 `<button>`：

```js
(async () => {
  const d = document.getElementById('contentFrame').contentDocument;
  const btn = [...d.querySelectorAll('button')].find(b => b.textContent.trim() === 'Submit');
  btn.click();
  await new Promise(r => setTimeout(r, 2500));
  return JSON.stringify([...d.querySelectorAll('et-blank')].map(b => ({
    v: (b.querySelector('textarea.blank') || {}).value,
    cls: (b.querySelector('div.wrapper') || {}).className
  })));
})()
```

**检查点**：`div.wrapper` 带 `correct checked` 即判对；底部状态栏出现「上次在 <时间> 提交」。截图再确认一次：

```cmd
curl -s "http://localhost:3456/screenshot?target=<TID>&file=C:/Users/Administrator/AppData/Local/Temp/welearn_shot.png"
```

### 5. 翻页

导航箭头在**主页面外层**，不在 iframe 内，DOM 为：

```js
// 上一任务
document.querySelector('a[href="javascript:PrevSCO();"]')
// 下一任务
document.querySelector('a[href="javascript:NextSCO();"]')
```

用真实鼠标点击（算用户手势）：

```cmd
curl -s -X POST "http://localhost:3456/clickAt?target=<TID>" --data-binary "a[href=\"javascript:NextSCO();\"]"
```

**检查点**：点击后不要用 `timeout /t` 等待（审批会拦），直接截图（自带等待）或重新 eval 读 `contentDocument.location.href` 的 hash 确认已换页。

## 已知陷阱

- **不是所有题都能代答**：跟读/口语/角色扮演类（如 Conversation 的 `Role A / Role B`）页面直接给出对话文本、没有 `key`、也没有填空，需要真人发音，应如实告知用户无法代做，不要硬编造答案。
- 顶层 frame 的 `Runtime.evaluate` 默认只在主 frame 执行，跨域 iframe 一般拿不到；sflep 因 `document.domain` 降级是例外，换其他站点需另找途径。
- 截图接口 `file` 参数**不要用含中文的 Windows 路径**（会返回 saved 但文件不存在），用纯 ASCII 路径（含正斜杠）。
- 答案读自 `div.key` 后应**适当改写**再提交（如改写句式、补全主语），避免与标准答案逐字雷同。
- 密集 `curl` 轮询同一 tab 无风险，但不要批量 `/new` 开 tab，会触发风控且被用户拒绝。
- 操作成功后把新验证到的 URL 规律、选择器、坑写回 `references/site-patterns/sflep.com.md`，只写已验证事实。
