import threading
from pathlib import Path
from typing import Any, Callable, List, Optional
from .configuration import _parse_config_decls
from .events import is_known, suggest
from .host import HostAPI, HostServices
from .ui import PluginUI


class Worker:
    """spawn_worker 返回的线程句柄：停止信号、线程对象与停止方法。

    长循环 worker 应周期检查 stop_event；插件卸载时 SDK 自动置位并 join，
    即使插件忘记注册 teardown 也不会永久残留。"""

    def __init__(self, thread: threading.Thread, stop_event: threading.Event, name: str):
        self.thread = thread
        self.stop_event = stop_event
        self.name = name

    def stop(self, timeout: float = 2.0) -> bool:
        """置位停止信号并等待线程退出；返回是否在超时内停止"""
        self.stop_event.set()
        self.thread.join(timeout)
        return not self.thread.is_alive()


# worker 线程本地自省：ctx.current_worker 在 worker 线程内返回自身句柄
_worker_local = threading.local()


def current_worker() -> Optional[Worker]:
    return getattr(_worker_local, "worker", None)


class PluginContext:
    """传给插件 setup() 的能力面：注册 hooks/commands/tools/上下文补充/外部接口，
    以及类用户操作（submit_turn/notify/ctx.ui）。

    所有注册自动带 owner=插件 id，插件卸载时整体注销。
    """

    def __init__(self, pid: str, dir_path: Path, manifest: dict, source: str, config, workspace: Path, *, host: HostAPI):
        self.host = HostServices(host, owner=pid)
        self._closed = False
        self.plugin_id = pid
        self.dir = dir_path
        self.manifest = manifest
        self.source = source
        self.config = config
        self.workspace = workspace
        # plugin.json 的 config 声明（设置面板插件页与 ctx.settings 缺省值的依据）
        self.config_decls: List[dict] = _parse_config_decls(manifest, pid)
        self.log = self.host.logging.get_logger(f"plugins.{pid}")
        self.ui = PluginUI(self)
        self._teardowns: List[Callable] = []
        self._workers: List[Worker] = []

    @property
    def runtime(self) -> dict:
        """Advanced compatibility view of app/runner references; prefer higher-level methods."""
        return self.host.runtime.snapshot()

    @property
    def session(self):
        return self.host.sessions.get_session()

    @property
    def cancelled(self):
        """当前线程的回合取消事件（threading.Event 或 None）。

        工具执行期宿主已在线程上挂好；长循环/可切片工作应按 cancelled.is_set()
        及时退出。None 表示脱离回合（后台独立线程），按不可取消处理。
        传给 ctx.ui 各原语的 cancelled 参数缺省时即自动使用本事件。"""
        return self.host.runtime.cancelled()

    def execution_scope(self) -> str:
        """当前线程的执行域：main（主代理回合）/subagent（后台子代理任务）/
        workflow（工作流实例）/unknown（未标记线程，如插件自起 worker、主线程）。

        替代按线程名前缀判身份的旧约定；插件可据此拒绝子代理递归调用等。"""
        return str(self.host.runtime.scope() or "unknown")

    @property
    def turn_active(self) -> bool:
        """当前是否有回合进行中（只读；替代裸读 runner.busy）"""
        runner = self.runtime.get("runner")
        return bool(getattr(runner, "busy", False)) if runner is not None else False

    @property
    def current_worker(self) -> Optional[Worker]:
        """worker 线程内返回自身句柄（含 stop_event）；非 worker 线程返回 None"""
        return current_worker()

    def spawn_worker(self, fn: Callable[[], Any], name: str = "worker", daemon: bool = True,
                     stop_event: Optional[threading.Event] = None) -> Worker:
        """启动插件后台工作线程（标准库惯例：fn 为普通无参函数，签名零绑架）。

        停止信号两种用法（可混用）：
          - 闭包自管：传入自己的 stop_event，fn 内周期检查 stop_event.is_set()
          - 线程内自省：fn 内任意深度经 ctx.current_worker.stop_event 检查

        插件卸载时 close() 自动置位 stop_event 并 join（最多 2 秒/线程），
        未退出的记 warn——忘记 register_teardown 也不会永久残留。
        """
        self._ensure_active()
        ev = stop_event if stop_event is not None else threading.Event()
        full_name = f"bawcode-plugin-{self.plugin_id}-{name}"
        holder: dict = {}

        def _run():
            _worker_local.worker = holder["worker"]
            try:
                fn()
            except (Exception, SystemExit) as exc:
                self.log.warn("worker %s 异常退出: %r", full_name, exc)
            finally:
                _worker_local.worker = None

        thread = threading.Thread(target=_run, name=full_name, daemon=daemon)
        worker = Worker(thread, ev, full_name)
        holder["worker"] = worker
        self._workers.append(worker)
        thread.start()
        return worker

    def _stop_workers(self) -> None:
        """close 兜底：全部 worker 置位停止信号并限时 join"""
        workers, self._workers = self._workers, []
        for w in workers:
            w.stop_event.set()
        for w in workers:
            if w.thread is threading.current_thread():
                continue  # worker 在自己的线程里触发卸载：join 自己会死锁
            w.thread.join(2.0)
            if w.thread.is_alive():
                self.log.warn("worker %s 未在 2s 内退出（线程仍在运行）", w.name)

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_active(self) -> None:
        if self._closed:
            raise RuntimeError(f"Plugin {self.plugin_id} has been unloaded")

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def set_setting(self, key: str, value: Any) -> Any:
        self._ensure_active()
        return self.host.plugins.set_setting(self.plugin_id, key, value, self.config)

    def unregister_hook(self, event: str, handler: Optional[Callable] = None, name: str = "") -> int:
        return self.host.hooks.unregister_hook(event, handler, owner=self.plugin_id, name=name, match_all=True)

    def interrupt_turn(self) -> bool:
        return self.host.runtime.interrupt()

    def close(self) -> None:
        """Run cleanup exactly once, including after a failed setup (workers first, teardowns LIFO)."""
        if self._closed:
            return
        self._closed = True
        self._stop_workers()  # 先停后台线程的消费者，再释放 teardown 里的资源
        callbacks, self._teardowns = self._teardowns, []
        for fn in reversed(callbacks):
            try:
                fn()
            except (Exception, SystemExit) as exc:
                self.log.warning("Plugin cleanup failed: %s", exc)

    @property
    def settings(self) -> dict:
        """插件配置实时视图：声明缺省 + config.plugins_config[<id>] 持久化值（后者覆盖）。

        每次访问都重读宿主配置——设置面板里的改动无需重载即可被插件读到；
        需要动态行为的插件请在处理函数内读取本属性，而非在 setup 时缓存。"""
        data = (getattr(self.config, "data", None) or {})
        persisted = dict((data.get("plugins_config") or {}).get(self.plugin_id) or {})
        vals = {d["key"]: d["default"] for d in self.config_decls if d.get("default") is not None}
        vals.update(persisted)
        return vals

    # ---- hooks ----

    def _warn_unknown_event(self, event: str) -> None:
        """目录外事件 warn 一次：多为拼写错误；自定义互通事件属预期用法可忽略"""
        if not is_known(event):
            hint = suggest(event)
            self.log.warn(
                "注册的事件 %r 不在内置目录（%s），不会响应宿主生命周期；若为插件间自定义事件可忽略",
                event, f"是否想用 {hint!r}？" if hint else "无相近事件名",
            )

    def register_hook(
        self, event: str, handler: Optional[Callable] = None, priority: int = 100, name: str = ""
    ):
        """注册 hook 处理函数（装饰器或直接传 fn）；语义见插件开发指南的事件目录。
        目录内事件名可从 bawcode_sdk.events 以常量引用，避免拼写错误"""
        self._warn_unknown_event(event)
        def bind(fn):
            self._ensure_active()
            return self.host.hooks.register_hook(event, fn, priority=priority, owner=self.plugin_id, name=name)
        return bind(handler) if handler is not None else bind

    def register_user_message_supplement(self, fn: Callable[[dict], Any], priority: int = 100):
        """注册用户消息补充：fn(payload) -> str|None；非 None 文本写入时焊进该条
        user 消息（user_supplement 字段），出站时以 <system> 块拼在消息正文开头。
        payload 带 user_message/project_id/session_id。写入后字节冻结，
        前缀缓存友好；注意内容随消息长期存在，只适合与该消息语义绑定的补充
        （如 RAG 按消息召回、按消息内容的判定提示），不适合全局动态状态。"""
        self._ensure_active()
        return self.host.hooks.register_hook(
            "user_message_supplement", fn, priority=priority, owner=self.plugin_id, name="supplement"
        )

    def register_ui_tree(self, fn: Callable[[dict], Any], priority: int = 100):
        """注册每帧会话树节点回调；返回 TreeNode 或 TreeNode 列表。"""
        self._ensure_active()
        return self.host.hooks.register_hook("ui_tree_nodes", fn, priority=priority, owner=self.plugin_id, name="ui_tree")

    def register_ui_bottom(self, fn: Callable[[dict], Any], priority: int = 100):
        """注册每帧底部 ANSI 文本行回调；返回字符串或字符串列表。"""
        self._ensure_active()
        return self.host.hooks.register_hook("ui_bottom_rows", fn, priority=priority, owner=self.plugin_id, name="ui_bottom")

    def register_external_api(self, event: str, fn: Optional[Callable] = None, url: str = "", priority: int = 50):
        """插件侧实现 external_apis 同名扩展点（如 computer_use/memory_write）。
        传 fn 直接挂进程内处理函数；传 url 挂 HTTP POST 处理函数。"""
        self._ensure_active()
        self._warn_unknown_event(event)
        if fn is not None:
            return self.host.hooks.register_hook(event, fn, priority=priority, owner=self.plugin_id, name="api")
        if url:
            return self.host.hooks.register_hook(
                event, self.host.hooks.http_handler(event, url), priority=priority, owner=self.plugin_id, name="api"
            )
        raise ValueError("register_external_api 需要 fn 或 url")

    def call(self, event: str, payload: Optional[dict] = None, default: Any = None) -> Any:
        """触发变换链事件（可与宿主/其他插件互通）"""
        return self.host.hooks.call_hook(event, payload, default=default)

    def collect(self, event: str, payload: Optional[dict] = None) -> List[Any]:
        """触发观察链事件，收集全部非 None 结果"""
        return self.host.hooks.collect_hook(event, payload)

    # ---- commands ----

    def register_command(
        self,
        name: str,
        hint: str = "",
        usage: str = "",
        aliases: Optional[List[str]] = None,
        handler: Optional[Callable] = None,
        completer: Optional[Callable] = None,
    ):
        """注册斜杠命令：handler(ctx, args)；completer(config, arg) -> [{name,hint}, ...]"""
        def bind(fn):
            self._ensure_active()
            source = f"plugin:{self.plugin_id}"
            result = self.host.commands.register(name, hint=hint, usage=usage, aliases=aliases, handler=fn, source=source)
            if completer is not None:
                self.host.commands.register_arg_completer(name, completer, source=source)
            return result
        return bind(handler) if handler is not None else bind

    def register_arg_completer(self, name: str, fn: Callable):
        """为任意命令（含内建）扩展参数补全；插件卸载时仅注销自己注册的补全器"""
        self._ensure_active()
        self.host.commands.register_arg_completer(name, fn, source=f"plugin:{self.plugin_id}")

    # ---- tools（模型可见）----

    def register_tool(
        self, name: Optional[str] = None, description: str = "", usage: str = "", schema: Optional[dict] = None,
        safe: bool = False, safe_actions: Optional[list] = None,
    ):
        """注册模型可见工具（进工具清单，走统一权限/确认/限额管线）；装饰器用法：
            @ctx.register_tool(name="my_tool", description="...", schema={...})
            def my_tool(**kwargs): ...

        safe=True 声明免确认工具（纯交互/无副作用类）：所有访问模式直接放行，
        与宿主 SAFE_TOOLS 成员同待遇——问用户/委派任务类工具先确认"能调用"纯属打扰。
        仅对确无副作用的工具使用；标志随插件卸载自动消失。
        safe_actions 为 action 参数级白名单：分发式工具（按 action 分发内部操作的单工具）可声明其中纯观测动作免确认，其余 action 照常过门禁。
        """
        def decorator(func: Callable) -> Callable:
            self._ensure_active()
            self.host.tools.register(name=name or func.__name__, description=description, usage=usage, schema=schema, owner=self.plugin_id, safe=safe, safe_actions=safe_actions)(func)
            return func

        return decorator

    # ---- 类用户操作 ----

    def submit_turn(self, text: str, images: Optional[List[str]] = None) -> str:
        """以用户语义提交消息及附件。

        空闲时开启回合，忙碌时整条消息排队。
        """
        text = (text or "").strip()
        if not text:
            return "[空消息，未提交]"
        runner = self.runtime.get("runner")
        if runner is None:
            self.log.warn("submit_turn 失败：runner 未注入")
            return "[回合调度器未就绪，消息未提交]"
        submit = getattr(runner, "submit_message", None)
        if callable(submit):
            return str(submit(text, images) or "")
        if images:
            return "[调度器不支持图片附件，消息未提交]"
        if runner.start(text):
            return "[已提交，新回合开始]"
        return str(runner.submit(text) or "")

    def run_when_idle(self, callback: Callable) -> Any:
        """在调度器空闲锁内执行会话结构操作。"""
        runner = self.runtime.get("runner")
        run = getattr(runner, "run_when_idle", None)
        if not callable(run):
            return {"ok": False, "message": "调度器不支持原子会话操作"}
        outcome = run(callback)
        ok, result = outcome if isinstance(outcome, (tuple, list)) and len(outcome) == 2 else (False, None)
        if not ok:
            return {"ok": False, "message": "回合进行中：请先停止后再操作"}
        return result

    def insert_to_input(self, text: str) -> bool:
        """把文本插入主输入框当前光标位置，并刷新 UI。

        返回是否成功。失败常见原因：宿主 UI 未就绪（无头/测试桩）、
        输入框被弹窗接管（confirm/ask/choose/line）。"""
        text = str(text or "")
        if not text:
            return False
        app = self.runtime.get("app")
        if app is None:
            return False
        # 输入框被弹窗接管期间不写入：避免污染弹窗内嵌输入
        if getattr(app, "_dialog_active", False):
            return False
        insert = getattr(app, "_buf_insert", None)
        if not callable(insert):
            return False
        try:
            insert(text)
            render = getattr(app, "render", None)
            if callable(render):
                render()
            return True
        except Exception as exc:
            self.log.warn("insert_to_input 失败: %r", exc)
            return False

    def notify(self, text: str) -> None:
        """用户可见通知：写入会话系统消息（对话树可见，同命令反馈 _echo 的呈现），
        并刷新 UI 消息缓存（只改不渲染，帧循环统一上屏——agent 线程同款约定）"""
        text = (text or "").strip()
        if not text:
            return
        self.host.runtime.notify(text)


    def request_llm_retry(self) -> bool:
        """请求重试当前失败的 LLM 请求：仅当回合正处于 API 错误等待态（瞬态错误
        自动重试耗尽后，终端提示 Ctrl+Y 重试）时有效；返回是否成功触发。"""
        app = self.runtime.get("app")
        if app is None:
            return False
        fn = getattr(app, "request_llm_retry", None)
        return bool(fn()) if callable(fn) else False

    def register_teardown(self, fn: Callable[[], Any]) -> Callable:
        """注册卸载回调：插件被卸载/重载/禁用回滚时按注册顺序执行（异常隔离）。

        用于停止 setup 期间启动的后台线程、释放端口/文件句柄等资源——没有它，
        /plugin reload 后旧线程会残留（模块级全局变量不跨重载保留，无法自行停止）。"""
        self._ensure_active()
        self._teardowns.append(fn)
        return fn

    def storage_dir(self, scope: str = "project") -> Path:
        """插件专属持久化目录（自动创建）。

        scope="project"（缺省）：{workspace}/.bawcode/plugin-data/<id>/，按项目隔离；
        scope="global"：{宿主根}/data/plugin-data/<id>/，跨项目共享——注意全局目录
        无跨实例写锁，多实例并发写入需插件自行保证原子性（临时文件+replace）。"""
        if scope == "project":
            base = self.workspace / ".bawcode" / "plugin-data"
        elif scope == "global":
            base = Path(self.host.runtime.HOST_ROOT) / "data" / "plugin-data"
        else:
            raise ValueError(f"storage_dir scope 须为 project 或 global，得到 {scope!r}")
        d = base / self.plugin_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def __repr__(self) -> str:  # pragma: no cover
        return f"PluginContext({self.plugin_id}, dir={self.dir.name})"
