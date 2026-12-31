"""得力E+ 签到流程 —— 全项目唯一实现，GUI 与 CLI 共用。

职责：编排设备操作完成「启动模拟器 → 打开 App → 进入登录页 → 逐账号
登录 → 定位 → 打卡 → 登出」，通过两个回调把进度交给调用方渲染：
    on_account(phone, state, message)   state: running / done / failed
    on_run(state, message)              state: started / finished / aborted
所有可能卡住的等待都带超时；停止令牌在每个阶段边界生效。

# 改造记录（2026-12-30，lxz fork）
原版在登录后等待「智能考勤」入口（ATTENDANCE_ENTRY）再点击进入打卡页，
并以「同意并继续」弹窗作为登录成功标志。实测本单位 App 版本（3.5.x）
登录后**直接落在打卡页**（工作台 → 今日考勤卡片），两个锚点都不存在。

新版逻辑（2026-12-31 三次改造，只等自动打卡，绝不手动打）：
1. 登录点击后不再等任何中间页：直接轮询打卡页状态文案
   （已在打卡/打卡位置内/不在打卡/正在获取当前位置），见即就绪；
   「同意并继续」降级为普通遮挡弹窗——出现就点掉，不当成功标志。
2. 到点 App 会**自动打卡并弹出结果页**（「打卡成功」标题 + 左上角叉）。
   本程序不做任何手动打卡（重复打卡会污染考勤记录）：打卡页就绪后
   连续轮询结果页最长 60 秒——抓到「打卡成功」→ 关叉 → 标记成功 →
   下一个账号。
3. 60 秒内没有结果页（没到自动打卡过程 / 停在打卡页）：改认「已打卡」
   等已打卡标记——识别到 → 标记已打卡并直接略过该账号（不做任何操作）；
   都没有 → 不做任何操作，继续下一个账号。绝不盲点、绝不报误判失败。
4. 关叉防呆：只有「打卡成功」在屏上才碰左上角叉——打卡主页左上角是
   三道杠（误点会进组织页卡死），没有弹窗标志绝不按坐标点击。
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Mapping

from ..config import mask_phone
from ..device import (
    AndroidDevice,
    AppLaunchError,
    DeviceError,
    ElementTimeoutError,
    StopRequested,
    create_device,
)
from ..log import get as get_logger

Package = "com.delicloud.app.smartoffice"
ResourcePrefix = f"{Package}:id/"

# ---------- 界面元素选择器 ----------
# 文本类控件统一用 resource-id 精确到 TextView，避免误匹配


def _text(text: str) -> str:
    return f"//android.widget.TextView[@text='{text}']"


def _any_text(text: str) -> str:
    """不限定控件类别的文本精确匹配（只用于通用弹窗按钮）。

    弹窗按钮不能锁死 TextView：实测第三方弹窗（模拟器上装的其他 App）用的是
    android.widget.Button，锁 TextView 时选择器判否 → 弹窗关不掉；而 uiautomator
    的 dump 只返回最上层窗口，弹窗一挡，底层的目标元素就整层"消失"，
    只能一路等到超时。放宽为任意控件，得力自己的 TextView 弹窗同样命中。
    """
    return f"//*[@text='{text}']"


def _contains(fragment: str) -> str:
    """文本模糊匹配（App 改版文案会漂移，如 范围->位置，用 contains 兼容新旧版）。"""
    return f"//android.widget.TextView[contains(@text,'{fragment}')]"


def _contains_any(fragment: str) -> str:
    """文本模糊匹配，不锁控件类别（结果页标题等可能是 ImageView/Button 组合）。"""
    return f"//*[contains(@text,'{fragment}')]"


PHONE_INPUT = f"//android.widget.EditText[@resource-id='{ResourcePrefix}et_phone']"
PASSWORD_INPUT = (
    f"//android.widget.EditText[@resource-id='{ResourcePrefix}et_password']"
)

SKIP_AD = _text("跳过")  # 启动广告页
MINE_TAB = _text("我的")  # 底部导航
SETTINGS_ITEM = _text("设置")
LOGOUT_ITEM = _text("退出登录")
CONFIRM_BUTTON = _any_text("确定")  # 各类弹窗的确认（不锁控件类别，兼容 Button 弹窗）
# 会话失效弹窗（首次打开 App 时最多弹一次）：启动后由后台线程盯着，出现即点「确定」
EXPIRED_HINT = _contains("账号已失效")
LOGIN_BUTTON = _text("登录")
AGREE_BUTTON = _any_text("同意并继续")  # 协议弹窗：得力用 TextView，他方 App 用 Button
# 打卡页状态（得力E+ 3.0 改版后文案为“打卡位置内”，老版本为“打卡范围内”，
# 用 contains 统一兼容；定位完成前会一直停在“正在获取当前位置”）
IN_RANGE = _contains("已在打卡")
IN_RANGE_V2 = _contains("打卡位置内")
OUT_RANGE = _contains("不在打卡")
GETTING_LOCATION = _contains("正在获取当前位置")
REFRESH_BUTTON = _text("刷新")
# 中央打卡大按钮：文字随时间变（上班打卡/下班打卡），必须精确匹配——
# 用 contains 会把「已在打卡范围」状态文字也当成按钮反复点（18:16 实测事故）。
# 注意：从 v1.6.0 起本程序**不再手动点打卡按钮**（重复打卡污染考勤记录），
# 只等 App 到点自动打卡并抓取结果页，所以这里不再保留按钮选择器。
# 打卡结果页标志文字：只认「打卡成功」。
# 注意不能用「考勤记录」当标志——打卡主页上本来就常驻「考勤记录」入口，
# 拿它判弹窗会恒判"弹窗在屏"，导致没弹窗也去点左上角叉（2026-12-30
# 实测回归：误点三道杠 + 误报自动打卡已完成）。任意控件模糊匹配：
# 结果页标题可能是 ImageView/大字号自定义控件，锁 TextView 会判否。
POPUP_SUCCESS = _contains_any("打卡成功")
POPUP_MARKERS = (POPUP_SUCCESS,)
# 已打卡标记：本日已打过卡时打卡页/详情里出现的文字（用户截图 1，如「已打卡」）。
# 注意与范围状态「已在打卡」（IN_RANGE）区分：两者不是同一串文字，不会互相命中。
ALREADY_PUNCHED = _contains_any("已打卡")
ALREADY_PUNCHED_MARKERS = (ALREADY_PUNCHED,)

# 登录页候选：广告(跳过) / 已登录(我的) / 目标(登录)
LAUNCH_CANDIDATES = (SKIP_AD, MINE_TAB, LOGIN_BUTTON)
# 打卡页判定：登录后直接就在打卡页（本单位 App 版本无「智能考勤」中间页）。
# 除四种状态文案外，再加上打卡页独有的卡片标题（用户截图 1：今日考勤 /
# 我的考勤记录）——状态文案可能短暂不渲染，卡片标题一定在，识别更稳。
PUNCH_CARD_TITLES = (_text("今日考勤"), _text("我的考勤记录"))
HOME_CANDIDATES = (
    IN_RANGE,
    IN_RANGE_V2,
    OUT_RANGE,
    GETTING_LOCATION,
) + PUNCH_CARD_TITLES
# 考勤页候选：在内 / 在外 / 仍在定位中（定位中触发重新注入虚拟定位）
RANGE_CANDIDATES = (IN_RANGE, OUT_RANGE, GETTING_LOCATION)

# MuMu 1080P 分辨率下，设置页向上滑动以露出"退出登录"（0.2s 快滑，慢滑易被当成拖拽）
SCROLL_UP = (515, 1662, 515, 457, 0.2)
MAX_SWIPE_ATTEMPTS = 4

ENTER_LOGIN_TIMEOUT = 120  # 从打开 App 到见到登录按钮的总时限
ENTER_HOME_TIMEOUT = 60  # 登录后等待打卡页出现的时限
PUNCH_TIMEOUT = 90  # 等待"已在打卡范围内"的时限
EXPIRED_WATCH_INTERVAL = 0.5  # 失效弹窗监听线程的轮询间隔

# --- 自动打卡结果等待（用户定稿 2026-12-31） ---
# 打卡页就绪后只等 App 自动打卡并弹结果页，**绝不手动打卡**。
# 连续轮询「打卡成功」结果页，最长 60 秒；窗口内抓到→关叉→标记成功。
RESULT_POPUP_WAIT = 1.0  # 打卡页就绪后先静默等 App 自动弹结果页（渲染/动画）的秒数
AUTO_PUNCH_WAIT = 60.0  # 等自动打卡结果页的总窗口（用户要求约 1 分钟）
AUTO_PUNCH_POLL = 0.2  # 结果页轮询间隔（成功页可能一闪而过，抓高频点）
# 结果页截图（1080x1920 实测）：✕ 中心 ≈ (87,161)，即 x/1080≈0.080、y/1920≈0.084
POPUP_CLOSE_X_RATIO = 0.080  # 相对屏幕宽的比例
POPUP_CLOSE_Y_RATIO = 0.084  # 相对屏幕高的比例
RESULT_CLOSE_TIMEOUT = 6.0  # 点叉后等结果页消失的时限（每 0.5s 复点一次叉）


class SignupFlow:
    """一次完整的批量签到运行。单次使用：创建后调用 run()（应在工作线程中）。"""

    def __init__(
        self,
        *,
        serial: str,
        emulator_path: str,
        emulator_num: str,
        users: Mapping[str, str],
        location: Mapping[str, float],
        debug: bool = False,
        close_emulator_after: bool = False,
        on_account: Callable[[str, str, str], None] | None = None,
        on_run: Callable[[str, str], None] | None = None,
        stop_check: Callable[[], bool] | None = None,
    ):
        self._serial = serial
        self._emulator_path = emulator_path
        self._emulator_num = emulator_num
        self._users = dict(users)
        self._location = dict(location)
        self._debug = debug
        self._close_emulator_after = close_emulator_after
        self._on_account = on_account or (lambda *a: None)
        self._on_run = on_run or (lambda *a: None)
        self._stop_check = stop_check or (lambda: False)
        self._log = get_logger("signup")
        self.device: AndroidDevice | None = (
            None  # run() 后持有设备对象（供退出时关闭模拟器）
        )
        self._expired_stop: threading.Event | None = None
        self._expired_thread: threading.Thread | None = None
        # 登录后/进打卡页时已抓到过「打卡成功」结果页（说明 App 已自动打卡）
        self._auto_punch_seen = False

    # ---------- 入口 ----------

    def run(self) -> bool:
        """执行签到。返回 True 表示本轮全部账号处理完毕（含个别失败）。"""
        self._emit_run("started", "调试签到" if self._debug else "")
        try:
            device = create_device(
                self._serial,
                self._emulator_path,
                self._emulator_num,
                logger=get_logger("device"),
            )
            device.set_stop_check(self._stop_check)
            self.device = device

            self._prepare_app(device)
            self._enter_login_page(device)

            failed = 0
            for phone, password in self._users.items():
                self._check_stop()
                self._emit_account(phone, "running", "")
                try:
                    self._signup_one(device, phone, password)
                except StopRequested:
                    raise
                except DeviceError as e:
                    self._log.error("账号 %s 签到失败: %s", mask_phone(phone), e)
                    self._emit_account(phone, "failed", str(e))
                    failed += 1
                    continue
                self._log.success("账号 %s 签到完成", mask_phone(phone))
                self._emit_account(phone, "done", "")

            total = len(self._users)
            if failed:
                self._emit_run(
                    "finished",
                    f"本轮结束：{total - failed}/{total} 成功，{failed} 失败",
                )
                return False
            self._emit_run("finished", f"本轮结束：{total}/{total} 全部成功")
            # 开关开启且模拟器由本程序启动时，签到完成后顺手关闭实例
            if (
                self._close_emulator_after
                and self.device is not None
                and self.device.started_by_us
            ):
                self._log.info("关闭由本程序启动的模拟器实例…")
                self.device.shutdown_instance()
            return True

        except StopRequested:
            self._log.info("签到已由用户停止")
            self._emit_run("aborted", "已停止")
            return False
        except DeviceError as e:
            self._log.error("签到中止: %s", e)
            self._emit_run("aborted", str(e))
            return False
        except Exception as e:  # 未知错误也不能让线程带着异常消失
            self._log.exception("未预期的错误: %s", e)
            self._emit_run("aborted", f"未预期的错误: {e}")
            return False
        finally:
            self._stop_expired_watcher()

    # ---------- 阶段 ----------

    def _prepare_app(self, device: AndroidDevice) -> None:
        self._check_stop()
        self._log.info("启动模拟器（实例 %s）…", self._emulator_num)
        device.start_emulator()
        # 进桌面先注入虚拟定位再打开 App（用户定稿 2026-12-31）：
        # App 首次定位请求发生在启动早期，开 App 前注入保证首次就读到考勤点
        # 坐标；所有账号共用这一个定位，无需重复注入。
        self._log.info("注入虚拟定位（所有账号共用）…")
        self._inject_location(device)
        # App 首次打开可能弹「账号已失效，请重新登录」：后台线程盯着，出现即点掉
        self._start_expired_watcher(device)
        self._log.info("打开得力E+ …")
        try:
            device.start_app(Package, timeout=30)
        except AppLaunchError as e:
            # 30 秒没启动成功视为卡死：关闭由本程序启动的模拟器再报错
            if device.started_by_us:
                device.shutdown_instance()
            raise AppLaunchError(f"{e}（已关闭由本程序启动的模拟器实例）") from e

    def _enter_login_page(self, device: AndroidDevice) -> None:
        """处理启动页：关广告、退出已登录账号，直到出现登录按钮。

        预算结束时释放失效弹窗监听线程（该弹窗只在 App 首次打开时可能出现）。
        """
        deadline = time.monotonic() + ENTER_LOGIN_TIMEOUT
        try:
            while True:
                self._check_stop()
                if time.monotonic() > deadline:  # 兜底：反复退出/弹窗时不至于无限循环
                    raise DeviceError(
                        f"{ENTER_LOGIN_TIMEOUT} 秒内未能进入登录页：请手动确认 App 界面"
                    )
                # 任何遮挡弹窗都会让底层控件在 dump 里消失，先清掉再判定
                self._dismiss_popup(device)
                try:
                    # 轮询窗口跟随剩余预算（避免小预算测试/收尾阶段空转）
                    remaining = max(0.5, min(5.0, deadline - time.monotonic()))
                    index, element = device.wait_any(
                        LAUNCH_CANDIDATES, timeout=remaining, poll=0.5
                    )
                except ElementTimeoutError:
                    continue

                if index == 0:  # 启动广告
                    element.click()
                    self._dismiss_popup(device)
                elif index == 1:  # 已有账号在登录状态，先退出
                    self._log.info("检测到已登录账号，正在退出…")
                    try:
                        self._logout(device)
                    except DeviceError as e:
                        # 会话可能已失效（后台线程正在关失效弹窗）：不中止整轮，
                        # 关一次弹窗后重进循环，下一轮多半就能看到登录页。
                        self._log.warning("退出登录未完成（%s），尝试回到登录页…", e)
                        self._dismiss_popup(device)
                else:
                    self._log.info("已进入登录页")
                    return
        finally:
            self._stop_expired_watcher()

    def _signup_one(self, device: AndroidDevice, phone: str, password: str) -> None:
        self._check_stop()
        self._auto_punch_seen = False  # 每账号独立：上一账号的自动打卡结果不带过来
        # 上一账号失败可能停在任意页面：先回到登录页再登录
        self._enter_login_page(device)
        self._log.info("正在登录 %s", mask_phone(phone))
        device.type_text(PHONE_INPUT, phone)
        device.type_text(PASSWORD_INPUT, password)
        # 登录点击可能被切换动画吞掉：不再以「同意并继续」为成功标志（本单位
        # App 登录后没有该弹窗、也没有「智能考勤」中间页）。这里只负责把
        # 「同意并继续」等遮挡弹窗点掉，页面识别统一交给 _wait_home 的
        # 状态机——它每轮先认页面（登录页/打卡页/结果页）再动作，
        # 主页渲染慢也不在本阶段误报。
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self._check_stop()
            self._dismiss_popup(device)
            # 还在登录页 = 点击没生效，补点登录按钮；一旦离开登录页
            # （打卡页/结果页/已打卡页）立刻收工，页面识别统一交给 _wait_home
            if device.exists(LOGIN_BUTTON):
                try:
                    device.click(LOGIN_BUTTON, timeout=2.0)
                except (ElementTimeoutError, DeviceError) as e:
                    self._log.debug("补点登录按钮失败（忽略）: %s", e)
            else:
                break
            time.sleep(0.3)

        # 主页一出现立刻注入虚拟定位——必须在 App 发起首次定位请求之前
        # （2026-12-30 实测：注入晚了 App 已按真实位置取过一次，页面停在
        # 「不在打卡」，点刷新也未必拉回来）
        self._inject_location(device)

        # 统一页面状态机：等打卡页就绪 → 等自动打卡结果 → 关叉标记成功。
        # 每轮先识别当前页面（登录页/打卡页/打卡成功页/已打卡），任何阶段
        # 弹出的结果页都能被认出并正确处理，不再各阶段各认各的字。
        self._wait_home(device)
        self._punch(device)
        self._logout(device)

    def _inject_location(self, device: AndroidDevice) -> None:
        try:
            device.set_location(
                float(self._location.get("latitude", 45.0)),
                float(self._location.get("longitude", 45.0)),
            )
        except DeviceError as e:
            self._log.warning("虚拟定位注入失败（继续，等打卡页内重试）: %s", e)

    def _wait_home(self, device: AndroidDevice) -> None:
        """登录后等待打卡页出现（统一页面识别状态机的第一段）。

        每轮先认页面、再动作，判断顺序固定（结果页优先级最高）：
        1. 「打卡成功」结果页在屏 → 关叉复检 → 记 _auto_punch_seen；
        2. 「已打卡」标记在屏 → 同样算自动打卡已完成（本日已打过）；
        3. 打卡页任一标志（状态文案 / 今日考勤 / 我的考勤记录 / 我的 tab）
           → 打卡页就绪，返回。
        结果页/已打卡可能在打卡页渲染之前弹出——先认页面文字再动作，
        不漏任何一种弹出时机（2026-12-31 两账号实测）。
        """
        self._log.info("等待打卡页出现（跳过智能考勤中间页）…")
        deadline = time.monotonic() + ENTER_HOME_TIMEOUT
        while True:
            self._check_stop()
            self._dismiss_popup(device)
            try:
                if any(device.exists(m) for m in POPUP_MARKERS):
                    self._log.info("识别到打卡成功结果页（打卡页出现前），先关闭它")
                    self._auto_punch_seen = True
                    self._close_result_popup(device)
                    self._wait_result_popup_closed(device)
                    continue
                if any(device.exists(m) for m in ALREADY_PUNCHED_MARKERS):
                    self._log.info("识别到已打卡标记（打卡页出现前）")
                    self._auto_punch_seen = True
                    # 已打卡标记在打卡页/详情页上，关掉遮挡弹窗后即可进入打卡阶段
                    self._dismiss_popup(device)
                    continue
            except DeviceError as e:
                self._log.debug("结果页/已打卡探测失败（忽略，重试）: %s", e)
            try:
                device.wait_any(HOME_CANDIDATES, timeout=2.0, poll=0.5)
                self._log.info("打卡页已就绪")
                return
            except ElementTimeoutError:
                pass
            if time.monotonic() > deadline:
                raise DeviceError(
                    f"登录后 {ENTER_HOME_TIMEOUT} 秒内未见打卡页"
                    "（状态文案/今日考勤/考勤记录均未出现）：请人工确认 App 界面"
                )

    def _punch(self, device: AndroidDevice) -> str:
        """打卡主流程：位置判定 → 等待 App 自动打卡结果页（绝不手动点打卡）。"""
        self._check_stop()
        deadline = time.monotonic() + PUNCH_TIMEOUT
        last_inject = 0.0
        while True:
            self._check_stop()
            # 自动打卡结果页可能在打卡页就绪前后任意时刻弹出并盖住全屏：
            # dump 只返回最上层窗口，一挡 RANGE_CANDIDATES 就全部"消失"，
            # 下面的 wait_any 会空转到 90 秒误报「等待打卡窗口超时」（2026-12-31
            # 第二账号实测：自动打卡成功页一直开着，脚本在位置循环里死等）。
            # 所以每轮先看结果页/已打卡标记，看到即处理并返回。
            try:
                if any(device.exists(m) for m in POPUP_MARKERS):
                    self._log.info("打卡页就绪期间弹出打卡成功结果页，点叉关闭")
                    self._close_result_popup(device)
                    self._wait_result_popup_closed(device)
                    return "success"
                if any(device.exists(m) for m in ALREADY_PUNCHED_MARKERS):
                    self._log.info("识别到已打卡标记（本日已打过卡），略过该账号")
                    return "already"
            except StopRequested:
                raise
            except DeviceError as e:
                self._log.debug("结果页/已打卡探测失败（忽略，重试）: %s", e)
            try:
                index, _ = device.wait_any(RANGE_CANDIDATES, timeout=2.0, poll=0.4)
            except ElementTimeoutError as e:
                if time.monotonic() > deadline:
                    raise DeviceError(
                        f"等待打卡窗口超时（{PUNCH_TIMEOUT} 秒）："
                        "请检查模拟器定位经纬度是否为考勤点附近"
                    ) from e
                continue
            if index == 0:
                break  # 已在打卡范围内
            if index == 1:
                # 不在打卡范围：点刷新等位置更新，直到进入范围或超时
                try:
                    device.click(REFRESH_BUTTON, timeout=2.0)
                    self._log.info("不在打卡范围，已点刷新等待位置更新")
                except DeviceError as e:
                    self._log.debug("点刷新失败（忽略）: %s", e)
                if time.monotonic() > deadline:
                    raise DeviceError(
                        f"始终不在打卡范围（{PUNCH_TIMEOUT} 秒）："
                        "请检查模拟器定位经纬度是否为考勤点附近"
                    )
                continue
            # index == 2：备用路径——打卡页仍卡在「正在获取当前位置」。
            # 正常情况下开 App 前注入的坐标直接生效；只有 App 没采纳时，
            # 页面已就绪再重新注入一次（节流 5s）触发位置更新。
            if time.monotonic() - last_inject >= 5.0:
                last_inject = time.monotonic()
                self._log.info("考勤页仍在定位中，重新注入虚拟定位以触发位置更新")
                try:
                    device.set_location(
                        float(self._location.get("latitude", 45.0)),
                        float(self._location.get("longitude", 45.0)),
                    )
                except DeviceError as e:
                    self._log.debug("重新注入定位失败（忽略）: %s", e)

        if self._debug:
            self._log.success("调试模式：已验证到打卡窗口，跳过实际打卡")
            return "debug"

        # === 只等自动打卡（用户定稿 2026-12-31） ===
        # 本程序不再手动点打卡按钮（重复打卡会污染考勤记录）。
        # 打卡页就绪前后都可能弹出结果页：无论哪个时机，_wait_home 和
        # 位置循环里都已经把「打卡成功」页关掉并记了 _auto_punch_seen；
        # 这里只负责打卡页就绪后到点自动打卡的等待窗口。
        if self._auto_punch_seen:
            self._log.success("打卡成功（页面识别阶段已确认打卡成功页/已打卡标记）")
            return "success"

        self._log.info("等待 App 自动打卡结果页（不手动打卡）…")
        time.sleep(RESULT_POPUP_WAIT)
        result = self._wait_auto_punch(device)
        if result == "success":
            self._log.success("打卡成功（识别到打卡成功页，已关闭结果弹窗）")
        elif result == "already":
            self._log.success("已打卡（识别到已打卡标记，直接略过该账号）")
        else:
            self._log.warning(
                "等待 %g 秒未识别到打卡成功页/已打卡标记：不做任何操作，继续下一个账号",
                AUTO_PUNCH_WAIT,
            )
        return result

    def _wait_auto_punch(
        self, device: AndroidDevice, timeout: float | None = None
    ) -> str:
        """等 App 自动打卡的结果，返回 "success" / "already" / "unknown"。

        连续轮询（AUTO_PUNCH_POLL）——结果页可能一闪而过，抓到任一瞬即处理：
        - 「打卡成功」在屏 → 关叉（_close_result_popup 自带防呆）→ success；
        - 「已打卡」标记在屏 → 不操作 → already（本日已打过卡，略过该账号）；
        - 窗口结束都没有 → 不点叉、不猜测、不报失败 → unknown。
        每轮先清普通遮挡弹窗（权限/协议），避免 dump 只返回最上层而误判。
        关叉后若界面仍被结果页盖着（叉点歪/动画未结束），立刻补点一次叉，
        绝不把「结果页还开着」当成"没识别到"死等满窗口（2026-12-31 实测）。
        """
        deadline = time.monotonic() + (AUTO_PUNCH_WAIT if timeout is None else timeout)
        while True:
            self._check_stop()
            try:
                if any(device.exists(m) for m in POPUP_MARKERS):
                    self._log.info("识别到打卡成功结果页，点叉关闭")
                    self._close_result_popup(device)
                    self._wait_result_popup_closed(device)
                    return "success"
                if any(device.exists(m) for m in ALREADY_PUNCHED_MARKERS):
                    self._log.info("识别到已打卡标记（本日已打过卡）")
                    return "already"
                self._dismiss_popup(device)
            except StopRequested:
                raise
            except Exception as e:  # dump 瞬断/控件消失：下一轮再试
                self._log.debug("结果页探测异常（忽略）: %r", e)
            if time.monotonic() >= deadline:
                return "unknown"
            time.sleep(AUTO_PUNCH_POLL)

    def _close_result_popup(self, device: AndroidDevice) -> bool:
        """关闭打卡结果弹窗——先确认「打卡成功」标志在屏上再动，绝不盲点。返回是否处理过。

        弹窗标志只有「打卡成功」（打卡主页常驻「考勤记录」入口，不能当标志）。
        弹窗不在屏幕上 = App 没弹结果页 / 已被关掉，直接跳过：
        打卡主页左上角是三道杠，此时按坐标点击会误进组织页（18:16 实测事故）。
        """
        in_popup = any(device.exists(m) for m in POPUP_MARKERS)
        if not in_popup:
            self._log.info("未见打卡成功页，跳过关闭")
            return False
        # 尝试1：文字类关闭按钮（叉的 content-desc 或 text，部分版本是"关闭"文字）
        for selector in (
            _any_text("关闭"),
            "//*[contains(@content-desc,'关闭')]",
        ):
            try:
                if device.exists(selector):
                    device.click(selector)
                    self._log.info("已点击关闭按钮: %s", selector)
                    return True
            except DeviceError:
                continue
        # 尝试2：按屏幕比例点左上角叉（弹窗标志在屏才走到这里）
        device.tap_ratio(POPUP_CLOSE_X_RATIO, POPUP_CLOSE_Y_RATIO)
        self._log.info(
            "已按坐标点左上角叉（%.3f, %.3f）关闭结果弹窗",
            POPUP_CLOSE_X_RATIO,
            POPUP_CLOSE_Y_RATIO,
        )
        return True

    def _wait_result_popup_closed(self, device: AndroidDevice) -> None:
        """点叉后等结果页真正消失：每 0.5 秒复点一次叉，最多 6 秒。

        关闭动画/点歪都可能让第一叉无效——不能只补一叉就交差，
        必须等「打卡成功」从屏上消失才算关掉，否则下一阶段全错。
        """
        deadline = time.monotonic() + RESULT_CLOSE_TIMEOUT
        while time.monotonic() < deadline:
            self._check_stop()
            if not any(device.exists(m) for m in POPUP_MARKERS):
                self._log.info("结果页已关闭")
                return
            self._log.info("结果页仍在屏上，补点左上角叉")
            try:
                self._close_result_popup(device)
            except DeviceError as e:
                self._log.debug("补叉失败（忽略）: %s", e)
            time.sleep(0.5)
        self._log.warning("结果页 6 秒内未能关闭（叉可能失效），继续后续流程")

    def _logout(self, device: AndroidDevice) -> None:
        """退出当前账号。

        实测：App 切换动画期间点击和上滑都可能无效，因此每一步都带验证：
        - 我的 -> 设置：以"设置"出现为准，无效就再点；
        - 露出退出登录：先直接找（多数情况动画结束后直接可见），不行再上滑；
        - 点退出登录：以「确定」弹窗出现为准，没弹就再点。
        每轮先看是否已在登录页——「账号已失效」弹窗被后台线程点掉后直接
        回到登录页，此时退出流程没有意义，立刻收工（2026-12-30 实测：
        不检查会空等 15 秒报「退出登录未完成」）。
        """
        self._check_stop()
        deadline = time.monotonic() + 15
        entered_settings = False
        while time.monotonic() < deadline:
            self._check_stop()
            if device.exists(LOGIN_BUTTON):
                self._log.info("已在登录页（无需退出，可能被失效弹窗重置）")
                return
            self._dismiss_popup(device)
            try:
                device.find(SETTINGS_ITEM, timeout=2.0, poll=0.3)
                self._log.info("已进入设置页")
                device.click(SETTINGS_ITEM, timeout=8)
                entered_settings = True
                break
            except ElementTimeoutError:
                # 设置没出现：可能还停在主页，补点「我的」tab
                with contextlib.suppress(DeviceError):
                    device.click(MINE_TAB, timeout=2.0)
        if not entered_settings:
            raise DeviceError(
                "15 秒内未能进入设置页（退出登录失败）：请人工确认 App 界面"
            )
        self._reveal_logout(device)
        self._tap_logout_confirmed(device)

    def _reveal_logout(self, device: AndroidDevice) -> None:
        """露出「退出登录」：等动画结束（快照对比的动态延时）后直接上滑。"""
        for attempt in range(1, MAX_SWIPE_ATTEMPTS + 1):
            self._check_stop()
            device.wait_ui_stable(timeout=2.5, interval=0.25)
            device.swipe(*SCROLL_UP)
            try:
                device.find(LOGOUT_ITEM, timeout=1.2, poll=0.3)
                self._log.info("第 %d 次上滑后露出「退出登录」", attempt)
                return
            except ElementTimeoutError:
                continue
        raise DeviceError("设置页未找到「退出登录」按钮：请人工确认 App 界面")

    def _tap_logout_confirmed(self, device: AndroidDevice) -> None:
        # 点击可能被吞：以「确定」弹窗出现为准，没弹就再点
        device.click_until(LOGOUT_ITEM, CONFIRM_BUTTON, timeout=15)
        device.click(CONFIRM_BUTTON, timeout=6)
        if not device.wait_gone(LOGOUT_ITEM, timeout=10):
            raise DeviceError("确认退出后界面未返回：请人工检查 App 状态")
        self._log.info("已退出登录")

    # ---------- 失效弹窗后台监听 ----------

    def _start_expired_watcher(self, device: AndroidDevice) -> None:
        """App 启动后开后台线程盯「账号已失效，请重新登录」弹窗，出现即点「确定」。

        该弹窗每个登录流程最多出现一次（首次打开 App 时可能弹），交给后台线程处理，
        主流程不必为它加分支；线程随 _enter_login_page 结束（幂等，重复调用无副作用）。
        """
        if self._expired_thread is not None:
            return
        stop = threading.Event()
        self._expired_stop = stop

        def watch() -> None:
            while not stop.is_set():
                if stop.wait(EXPIRED_WATCH_INTERVAL):
                    return
                try:
                    if device.exists(EXPIRED_HINT):
                        self._log.info("检测到「账号已失效」弹窗，点「确定」回到登录页")
                        device.click(CONFIRM_BUTTON, timeout=5)
                        return
                except StopRequested:
                    return
                except Exception as e:  # noqa: BLE001  与主线程并发 dump，瞬断当无事
                    self._log.debug("失效弹窗探测异常（忽略）: %r", e)

        self._expired_thread = threading.Thread(
            target=watch, name="expired-popup-watch", daemon=True
        )
        self._expired_thread.start()

    def _stop_expired_watcher(self, timeout: float = 2.0) -> None:
        """通知并等待监听线程退出（幂等，未启动时无副作用）。"""
        stop, thread = self._expired_stop, self._expired_thread
        self._expired_stop = self._expired_thread = None
        if stop is not None:
            stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def _dismiss_popup(self, device: AndroidDevice) -> None:
        """尽力关掉挡在最上层的确认类弹窗（「确定」/「同意并继续」）；不在时静默跳过。

        为什么必须主动关：uiautomator 的 dumpWindowHierarchy **只返回最上层窗口**，
        弹窗一出现，底层 Activity 的控件在层级里整体消失——屏幕上明明可见，
        程序却判定"不存在"。所以每次判定前先把已知遮挡弹窗清掉。
        """
        for selector in (CONFIRM_BUTTON, AGREE_BUTTON):
            try:
                if device.exists(selector):
                    device.click(selector)
                    self._log.info("关闭遮挡弹窗: %s", selector)
                    return
            except DeviceError as e:
                self._log.debug("关闭弹窗时出错（忽略）: %s", e)

    # ---------- 工具 ----------

    def _check_stop(self) -> None:
        if self._stop_check():
            raise StopRequested()

    def _emit_account(self, phone: str, state: str, message: str) -> None:
        self._on_account(phone, state, message)

    def _emit_run(self, state: str, message: str) -> None:
        self._on_run(state, message)
