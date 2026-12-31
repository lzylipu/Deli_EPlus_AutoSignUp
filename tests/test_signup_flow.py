"""SignupFlow 流程测试：ScriptedDevice 剧本机模拟 App 界面变迁。

打桩点只有 create_device（返回剧本设备），_prepare_app/_enter_login_page
都走真实实现，保证阶段编排本身被完整覆盖。

覆盖：完整流程阶段顺序、debugmode 跳过打卡、不在范围时刷新、打卡超时、
账号失败不中断后续账号、停止令牌即时生效、启动页处理、进度回调。

# 改造（2026-12-31 lxz fork，v1.6.0 只等自动打卡）
- 登录点击后直达打卡页（无「同意并继续」「智能考勤」锚点）；
- 本程序**绝不手动点打卡**（重复打卡污染考勤记录）：打卡页就绪后
  连续轮询 App 自动弹出的结果页最长 60 秒，抓到「打卡成功」→ 关叉 → 成功；
- 60 秒内没有结果页：认「已打卡」标记 → 直接略过该账号；都没有 →
  不做任何操作，继续下一账号（不报失败、不猜测）；
- 关叉防呆：只有 POPUP_MARKERS 在屏上才 tap_ratio 点左上角叉，绝不盲点
  （主页左上角是三道杠，误点进组织页卡死）；
- ScriptedDevice.tap_ratio 会触发 transitions（与真实点击语义一致）。
"""

from __future__ import annotations

import threading
import time

import pytest

import deli_eplus.core.signup as signup
from deli_eplus.core.signup import (
    AGREE_BUTTON,
    CONFIRM_BUTTON,
    IN_RANGE,
    LOGIN_BUTTON,
    LOGOUT_ITEM,
    MINE_TAB,
    OUT_RANGE,
    PASSWORD_INPUT,
    PHONE_INPUT,
    REFRESH_BUTTON,
    SETTINGS_ITEM,
    SKIP_AD,
    Package,
    SignupFlow,
)
from deli_eplus.device.exceptions import DeviceError, ElementTimeoutError

LOGIN_PAGE = {PHONE_INPUT, PASSWORD_INPUT, LOGIN_BUTTON}
# 打卡页（就绪态）：状态文案 + 底部导航（v1.6.0 起不再手动点打卡按钮）
PUNCH_PAGE = (IN_RANGE, MINE_TAB)
RESULT_PAGE = (signup.POPUP_SUCCESS,)  # 结果页标志只认「打卡成功」


class ScriptedDevice:
    """按剧本响应操作的假设备：screen 是当前可见元素集合。

    假设备默认超时很短（0.5s），让"元素不在"类失败快速暴露。
    """

    DEFAULT_TIMEOUT = 0.5

    def __init__(self, screen: set[str], transitions: dict | None = None):
        self.screen = set(screen)
        self.transitions = transitions or {}
        self.calls: list[tuple] = []
        self._stop = False

    def set_stop_check(self, check):
        self._check = check

    def start_emulator(self, timeout=180):
        self.calls.append(("start_emulator",))

    def start_app(self, package, timeout=60):
        self.calls.append(("start_app", package))

    def set_location(self, latitude, longitude, timeout=15):
        self.calls.append(("location", latitude, longitude))

    def wait_any(self, selectors, timeout=20, poll=0.5):
        for index, selector in enumerate(selectors):
            if selector in self.screen:
                return index, _ScriptedElement(self, selector)
        raise ElementTimeoutError(list(selectors), timeout)

    def find(self, selector, timeout=DEFAULT_TIMEOUT, poll=0.05):
        if selector not in self.screen:
            raise ElementTimeoutError([selector], timeout)
        return _ScriptedElement(self, selector)

    def click(self, selector, timeout=DEFAULT_TIMEOUT):
        element = self.find(selector, timeout=timeout)
        element.click()
        return element

    def tap_ratio(self, x_ratio, y_ratio):
        self.calls.append(("tap_ratio", x_ratio, y_ratio))
        self._apply(("tap_ratio", x_ratio, y_ratio))

    def click_until(
        self, selector, until_selector, *, timeout=15, poll=0.2, on_round=None
    ):
        """与真实实现同语义的剧本版：until 一出现即返回；否则重复补点源。

        剧本点击同步换屏，正常一轮或几轮内命中；上限循环防止意外时死循环，
        结束后抛 DeviceError 与真实实现对齐（上层按账号失败处理）。
        on_round 每轮先跑一次（真实实现借此清遮挡弹窗）。
        """
        last = None
        for _ in range(max(3, timeout)):
            if on_round is not None:
                on_round()
            if until_selector in self.screen:
                return _ScriptedElement(self, until_selector)
            try:
                self.click(selector, timeout=0.05)
            except ElementTimeoutError as e:
                last = e
        raise DeviceError(
            f"点击 {selector} 后未出现 {until_selector}（预算 {timeout} 秒）"
        ) from last

    def wait_ui_stable(self, timeout=3.0, interval=0.25):
        return None

    def type_text(self, selector, text, timeout=DEFAULT_TIMEOUT):
        if selector not in self.screen:
            raise ElementTimeoutError([selector], timeout)
        self.calls.append(("type", selector, text))

    def exists(self, selector):
        return selector in self.screen

    def wait_gone(self, selector, timeout=15, poll=0.05):
        return selector not in self.screen

    def swipe(self, *args, **kwargs):
        self.calls.append(("swipe",))
        self._apply(("swipe",))

    def _tap(self, selector):
        self.calls.append(("click", selector))
        self._apply(("click", selector))

    def _apply(self, key):
        handler = self.transitions.get(key)
        if handler:
            handler(self)


class _ScriptedElement:
    def __init__(self, device, selector):
        self._device = device
        self.selector = selector

    def click(self):
        self._device._tap(self.selector)


def goto(*elements):
    """界面变迁：清空当前屏幕后放置新元素集合。"""

    def apply(device: ScriptedDevice) -> None:
        device.screen.clear()
        device.screen.update(elements)

    return apply


def punch_transitions():
    """登录页 → 登录 → App 自动打卡结果页 → 关叉 → 打卡页 → 登出（全自动，无手动打卡）。"""
    return {
        ("click", LOGIN_BUTTON): goto(*RESULT_PAGE),
        # 弹窗标志在屏时才有的坐标点叉 → 回打卡页
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO): goto(
            *PUNCH_PAGE
        ),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(*LOGIN_PAGE),
    }


def make_flow(
    monkeypatch,
    screen,
    transitions,
    *,
    users=None,
    debug=False,
    stop=None,
    run_events=None,
    patch_punch_timeout=False,
    fast_delays=True,
):
    if patch_punch_timeout:
        monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 0.3)
    if fast_delays:
        # 自动打卡等待的固定等待在剧本测试里压缩，避免真实 sleep 拖慢测试
        monkeypatch.setattr(signup, "RESULT_POPUP_WAIT", 0.01)
        monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 0.3)
        monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)
    device = ScriptedDevice(screen, transitions)
    account_events: list[tuple] = []
    run_events = run_events if run_events is not None else []
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users=users or {"13800001111": "pw"},
        location={"latitude": 31.2, "longitude": 121.4},
        debug=debug,
        on_account=lambda p, s, m: account_events.append((p, s, m)),
        on_run=lambda s, m: run_events.append((s, m)),
        stop_check=(stop or (lambda: False)),
    )
    return device, flow, account_events, run_events


def test_full_flow_order_and_events(monkeypatch):
    device, flow, account_events, run_events = make_flow(
        monkeypatch, set(LOGIN_PAGE), punch_transitions()
    )
    ok = flow.run()

    assert ok is True
    calls = device.calls
    assert ("start_emulator",) in calls
    assert ("start_app", Package) in calls
    assert ("type", PHONE_INPUT, "13800001111") in calls
    assert ("type", PASSWORD_INPUT, "pw") in calls
    assert ("location", 31.2, 121.4) in calls
    # 阶段顺序：进桌面先注入定位 → 登录 → 关打卡成功弹窗 → 退出登录
    location_index = calls.index(("location", 31.2, 121.4))
    login_index = calls.index(("type", PHONE_INPUT, "13800001111"))
    close_index = calls.index(
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO)
    )
    logout_index = calls.index(("click", LOGOUT_ITEM))
    assert location_index < login_index < close_index < logout_index
    assert account_events[-1][1] == "done"
    assert run_events[-1][0] == "finished"
    assert "1/1" in run_events[-1][1]


def test_no_manual_punch_anywhere(monkeypatch):
    """v1.6.0 起绝不手动点打卡（重复打卡污染考勤记录）：只等 App 自动打卡结果页。"""
    device, flow, _, _ = make_flow(monkeypatch, set(LOGIN_PAGE), punch_transitions())
    assert flow.run() is True
    # 除登录/我的/设置/退出/确定/跳过等导航点击外，不得有任何打卡按钮点击
    selector_clicks = [c[1] for c in device.calls if c[0] == "click"]
    assert all("打卡" not in (s or "") for s in selector_clicks)


def test_auto_punch_wait_catches_late_result_page(monkeypatch):
    """打卡页就绪后 App 过一会儿才弹结果页：轮询窗口内抓到即成功并关叉。"""
    transitions = punch_transitions()

    def delayed_popup(d):
        goto(*PUNCH_PAGE)(d)

        def fire():
            time.sleep(0.2)
            d.screen.add(signup.POPUP_SUCCESS)

        threading.Thread(target=fire, daemon=True).start()

    transitions[("click", LOGIN_BUTTON)] = delayed_popup
    device, flow, _, _ = make_flow(
        monkeypatch, set(LOGIN_PAGE), transitions, fast_delays=False
    )
    monkeypatch.setattr(signup, "RESULT_POPUP_WAIT", 0.01)
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 3.0)
    monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)

    assert flow.run() is True
    ratio_taps = [c for c in device.calls if c[0] == "tap_ratio"]
    assert len(ratio_taps) >= 1  # 关叉执行（结果页常驻时还会补点一次，见下一条测试）


def test_auto_punch_close_popup_repeats_when_still_on_screen(monkeypatch):
    """关叉后结果页仍在屏上（点歪/动画没结束）→ 每 0.5s 复点叉直到消失或超时。"""
    device = ScriptedDevice(set(PUNCH_PAGE))
    device.screen.add(signup.POPUP_SUCCESS)  # 常驻不消失：模拟叉没点中
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 5.0)
    monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)
    monkeypatch.setattr(signup, "RESULT_CLOSE_TIMEOUT", 0.2)
    flow = _bare_flow()

    assert flow._wait_auto_punch(device) == "success"
    ratio_taps = [c for c in device.calls if c[0] == "tap_ratio"]
    assert len(ratio_taps) == 2  # 第一叉 + 复检补叉


def test_wait_result_popup_closed_repeats_tap_until_gone(monkeypatch):
    """结果页点叉后过一会儿才消失：复点叉直到「打卡成功」不在屏为止。"""
    device = ScriptedDevice(set(PUNCH_PAGE))
    monkeypatch.setattr(signup, "RESULT_CLOSE_TIMEOUT", 5.0)
    flow = _bare_flow()
    # 第 2 次 tap_ratio 后叉才生效（模拟关闭动画/首次点歪）
    state = {"taps": 0}
    old = device._apply

    def apply(key):
        old(key)
        if key[0] == "tap_ratio":
            state["taps"] += 1
            if state["taps"] >= 2:
                device.screen.discard(signup.POPUP_SUCCESS)

    device._apply = apply
    device.screen.add(signup.POPUP_SUCCESS)
    flow._wait_result_popup_closed(device)
    assert state["taps"] == 2
    assert not any(device.exists(m) for m in signup.POPUP_MARKERS)


def test_start_app_stops_residual_process_first(monkeypatch):
    """第二账号冷启动：start_app 必须先 app_stop 结束上一账号的残留进程。"""
    from deli_eplus.device import base as device_base

    calls: list[str] = []

    class FakeU2:
        def app_stop(self, pkg):
            calls.append(f"stop:{pkg}")

        def app_start(self, pkg):
            calls.append(f"start:{pkg}")

        def app_wait(self, pkg, timeout=5, front=True):
            calls.append(f"wait:{pkg}")
            return True

    dev = device_base.AndroidDevice("s")
    dev._u2 = FakeU2()

    import logging

    dev._log = logging.getLogger("device")
    dev.start_app("com.delicloud.app.smartoffice")
    assert calls[0] == "stop:com.delicloud.app.smartoffice"
    assert calls[1] == "start:com.delicloud.app.smartoffice"


def test_punch_location_loop_handles_covering_result_page(monkeypatch):
    """位置循环期间自动打卡结果页弹出盖住全屏：立刻识别关叉，绝不空转到 90 秒超时。

    2026-12-31 第二账号实测故障形态：打卡页就绪后 App 自动打卡弹结果页，
    dump 只返回最上层窗口 → RANGE_CANDIDATES 全部"消失" →
    wait_any 空转 90 秒 → 误报「等待打卡窗口超时（90 秒）…经纬度」。
    """
    monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 30)
    transitions = {
        # 点叉 → 结果页关闭，露出打卡页
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO): goto(
            *PUNCH_PAGE
        ),
    }
    device = ScriptedDevice(set(RESULT_PAGE), transitions)  # 全屏被结果页盖住
    flow = _bare_flow()
    assert flow._punch(device) == "success"
    ratio_taps = [c for c in device.calls if c[0] == "tap_ratio"]
    assert len(ratio_taps) == 1


def test_punch_location_loop_returns_already_marker(monkeypatch):
    """位置循环期间先看到「已打卡」标记：直接略过该账号，不做任何操作。"""
    monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 30)
    device = ScriptedDevice({IN_RANGE, MINE_TAB, signup.ALREADY_PUNCHED})
    flow = _bare_flow()
    assert flow._punch(device) == "already"
    assert device.calls == []


def test_punch_debug_mode_skips_punch(monkeypatch):
    """debug 模式：验证到打卡窗口即返回，不碰任何打卡相关操作。"""
    monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 30)
    device = ScriptedDevice(set(PUNCH_PAGE))
    flow = _bare_flow(debug=True)
    assert flow._punch(device) == "debug"
    assert device.calls == []


def test_already_punched_marker_skips_without_actions(monkeypatch):
    """60 秒内没等到结果页、但页面有「已打卡」标记 → 标记已打卡并直接略过，不做任何操作。"""
    device = ScriptedDevice({IN_RANGE, MINE_TAB, signup.ALREADY_PUNCHED})
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 0.3)
    monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)
    flow = _bare_flow()
    assert flow._wait_auto_punch(device) == "already"
    assert device.calls == []  # 不点叉、不点任何按钮


def test_auto_punch_wait_timeout_returns_unknown_without_failure(monkeypatch):
    """60 秒内既无成功页也无已打卡标记：不操作、不报失败，返回 unknown 继续下一账号。"""
    device = ScriptedDevice(set(PUNCH_PAGE))
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 0.3)
    monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)
    flow = _bare_flow()
    assert flow._wait_auto_punch(device) == "unknown"
    assert device.calls == []


def test_punch_returns_unknown_when_no_result_page(monkeypatch):
    """打卡页停着不动、无自动打卡结果、也无已打卡标记 → 整轮不失败，账号仍算完成。"""
    transitions = {
        ("click", LOGIN_BUTTON): goto(*PUNCH_PAGE),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(*LOGIN_PAGE),
    }
    device, flow, account_events, _ = make_flow(
        monkeypatch, set(LOGIN_PAGE), transitions
    )
    assert flow.run() is True
    states = {p: s for p, s, _ in account_events}
    assert states["13800001111"] == "done"
    assert not any(c[0] == "tap_ratio" for c in device.calls)


def test_auto_punch_seen_in_wait_home_counts_as_success(monkeypatch):
    """登录后 App 直接弹结果页 → _wait_home 关叉并记成功，不再白等 60 秒。"""
    device, flow, _, _ = make_flow(monkeypatch, set(LOGIN_PAGE), punch_transitions())
    assert flow.run() is True
    assert flow._auto_punch_seen is True


def test_close_result_popup_skips_when_no_popup(monkeypatch):
    """弹窗标志不在屏上时绝不盲点坐标（误点三道杠进组织页 = 18:16 实测事故）。"""
    device = ScriptedDevice(set(PUNCH_PAGE))
    flow = _bare_flow()
    handled = flow._close_result_popup(device)

    assert handled is False
    assert not any(c[0] == "tap_ratio" for c in device.calls)  # 无坐标点击


def test_close_result_popup_taps_x_when_popup_present(monkeypatch):
    """弹窗标志（打卡成功/考勤记录）在屏上：无文字关闭按钮 → 按坐标点叉。"""
    device = ScriptedDevice(set(RESULT_PAGE))
    flow = _bare_flow()
    handled = flow._close_result_popup(device)

    assert handled is True
    ratio_taps = [c for c in device.calls if c[0] == "tap_ratio"]
    assert len(ratio_taps) == 1
    assert ratio_taps[0][1] == signup.POPUP_CLOSE_X_RATIO
    assert ratio_taps[0][2] == signup.POPUP_CLOSE_Y_RATIO


def test_wait_auto_punch_catches_flash_result_page(monkeypatch):
    """成功页零点几秒即消失：连续轮询必须抓到那一瞬并关叉。"""
    device = ScriptedDevice(set(PUNCH_PAGE))
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 5.0)
    monkeypatch.setattr(signup, "AUTO_PUNCH_POLL", 0.05)
    flow = _bare_flow()

    def flash_popup():
        device.screen.add(signup.POPUP_SUCCESS)
        timer = threading.Timer(
            0.5, lambda: device.screen.discard(signup.POPUP_SUCCESS)
        )
        timer.daemon = True
        timer.start()

    flash_popup()
    assert flow._wait_auto_punch(device) == "success"
    assert any(c[0] == "tap_ratio" for c in device.calls)  # 关叉确实执行了


def test_wait_home_closes_blocking_result_popup(monkeypatch):
    """换号后结果弹窗盖住打卡页：等待循环检测到标志文字就点叉，不再白等 60 秒。"""
    transitions = {
        ("click", LOGIN_BUTTON): goto(*RESULT_PAGE),
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO): goto(
            *PUNCH_PAGE
        ),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(*LOGIN_PAGE),
    }
    device, flow, _, _ = make_flow(monkeypatch, set(LOGIN_PAGE), transitions)

    assert flow.run() is True
    first_close = device.calls.index(
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO)
    )
    assert first_close >= 0
    # 关叉后打卡页露出（IN_RANGE 在屏）——流程正常走下去
    assert ("click", LOGOUT_ITEM) in device.calls


def test_manual_punch_selectors_are_gone():
    """v1.6.0 起不再手动打卡：任何打卡按钮/确认按钮选择器都不应再存在于模块里。"""
    assert not hasattr(signup, "PUNCH_TEXTS")
    assert not hasattr(signup, "PUNCH_CONFIRM")
    assert not hasattr(signup.SignupFlow, "_manual_punch")


def test_debug_mode_skips_actual_punch(monkeypatch):
    transitions = {
        ("click", LOGIN_BUTTON): goto(*PUNCH_PAGE),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(*LOGIN_PAGE),
    }
    device, flow, _, _ = make_flow(
        monkeypatch, set(LOGIN_PAGE), transitions, debug=True
    )
    ok = flow.run()

    assert ok is True
    assert not any(c[0] == "tap_ratio" for c in device.calls)
    # 但登录、定位、登出等步骤都完整走了一遍
    assert ("click", LOGIN_BUTTON) in device.calls
    assert ("location", 31.2, 121.4) in device.calls
    assert ("click", LOGOUT_ITEM) in device.calls


def test_out_of_range_refreshes_until_in_range(monkeypatch):
    transitions = punch_transitions()
    # 改为：进入打卡页时"不在打卡位置内"，刷新两次后才进入范围
    transitions[("click", LOGIN_BUTTON)] = goto(
        OUT_RANGE, REFRESH_BUTTON, *PUNCH_PAGE[1:]
    )

    device = ScriptedDevice(set(LOGIN_PAGE), transitions)
    monkeypatch.setattr(signup, "AUTO_PUNCH_WAIT", 0.3)
    monkeypatch.setattr(signup, "RESULT_POPUP_WAIT", 0.01)
    state = {"refreshes": 0}
    old_apply = device._apply

    def apply(key):
        old_apply(key)
        if key == ("click", REFRESH_BUTTON):
            state["refreshes"] += 1
            if state["refreshes"] >= 2:
                device.screen.discard(OUT_RANGE)
                device.screen.add(IN_RANGE)

    device._apply = apply
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={"13800001111": "pw"},
        location={"latitude": 45, "longitude": 45},
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)

    assert flow.run() is True
    assert state["refreshes"] >= 2


def test_punch_window_timeout_marks_account_failed(monkeypatch):
    monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 0.3)
    monkeypatch.setattr(signup, "ENTER_HOME_TIMEOUT", 0.4)
    # 打卡页状态文案始终不出现：等待超时
    transitions = {
        ("click", LOGIN_BUTTON): goto(MINE_TAB),
    }
    run_events: list[tuple] = []
    _, flow, account_events, run_events = make_flow(
        monkeypatch,
        set(LOGIN_PAGE),
        transitions,
        run_events=run_events,
        patch_punch_timeout=False,
    )
    ok = flow.run()

    assert ok is False
    assert account_events[-1][1] == "failed"
    # 账号级失败不中止流程：以 finished 结束
    assert run_events[-1][0] == "finished"


def test_account_failure_continues_to_next_account(monkeypatch):
    monkeypatch.setattr(signup, "PUNCH_TIMEOUT", 0.3)
    monkeypatch.setattr(signup, "ENTER_HOME_TIMEOUT", 0.4)
    monkeypatch.setattr(signup, "ENTER_LOGIN_TIMEOUT", 1)
    transitions = {
        ("click", LOGIN_BUTTON): goto(MINE_TAB),
    }
    users = {"13800001111": "pw", "13800002222": "pw"}
    _, flow, account_events, _ = make_flow(
        monkeypatch,
        set(LOGIN_PAGE),
        transitions,
        users=users,
        patch_punch_timeout=False,
    )
    ok = flow.run()

    assert ok is False
    states = {p: s for p, s, _ in account_events}
    assert states["13800001111"] == "failed"
    assert "13800002222" in states  # 第二个账号仍被尝试


def test_stop_token_aborts_flow(monkeypatch):
    device, flow, _, run_events = make_flow(
        monkeypatch, set(LOGIN_PAGE), punch_transitions(), stop=lambda: True
    )
    ok = flow.run()

    assert ok is False
    assert run_events[-1][0] == "aborted"


def test_enter_login_page_handles_ad_and_logout():
    """广告页 → 跳过 → 已登录 → 退出 → 登录页。"""
    transitions = {
        ("click", SKIP_AD): goto(MINE_TAB),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(LOGIN_BUTTON),
    }
    device = ScriptedDevice({SKIP_AD}, transitions)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={},
        location={"latitude": 45, "longitude": 45},
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    flow._enter_login_page(device)

    assert ("click", SKIP_AD) in device.calls
    assert ("click", LOGOUT_ITEM) in device.calls
    assert LOGIN_BUTTON in device.screen


def test_enter_login_page_timeout(monkeypatch):
    monkeypatch.setattr(signup, "ENTER_LOGIN_TIMEOUT", 0.4)
    device = ScriptedDevice(set())  # 黑屏：什么都等不到
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={},
        location={"latitude": 45, "longitude": 45},
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    with pytest.raises(DeviceError) as exc:
        flow._enter_login_page(device)
    assert "登录页" in str(exc.value)


def test_logout_click_lost_then_retry(monkeypatch):
    """加固：点「退出登录」没弹确定 → 再点一遍，第二次生效。"""
    transitions = punch_transitions()
    counter = {"n": 0}

    def flaky_logout(d):
        counter["n"] += 1
        if counter["n"] >= 2:  # 第一次点击被吞，第二次才弹确定
            d.screen.clear()
            d.screen.update({CONFIRM_BUTTON})

    transitions[("click", LOGOUT_ITEM)] = flaky_logout
    device = ScriptedDevice(set(LOGIN_PAGE), transitions)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={"13800001111": "pw"},
        location={"latitude": 45, "longitude": 45},
        debug=True,
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)

    assert flow.run() is True
    logout_clicks = [c for c in device.calls if c == ("click", LOGOUT_ITEM)]
    assert len(logout_clicks) >= 2  # 确实重试了
    assert ("click", CONFIRM_BUTTON) in device.calls


def test_login_click_lost_then_retry(monkeypatch):
    """加固：登录点击被动画吞掉 → 以打卡页状态文案出现为准补点登录按钮。"""
    transitions = punch_transitions()
    counter = {"n": 0}

    def flaky_login(d):
        counter["n"] += 1
        if counter["n"] >= 2:  # 第一次点击被吞，第二次才进打卡页
            goto(*PUNCH_PAGE)(d)

    transitions[("click", LOGIN_BUTTON)] = flaky_login
    device = ScriptedDevice(set(LOGIN_PAGE), transitions)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={"13800001111": "pw"},
        location={"latitude": 45, "longitude": 45},
        debug=True,
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)

    assert flow.run() is True
    login_clicks = [c for c in device.calls if c == ("click", LOGIN_BUTTON)]
    assert len(login_clicks) >= 2


def test_close_emulator_after_signup_when_started_by_us(monkeypatch):
    """开关开启且模拟器由本程序启动 → 完成后自动关闭实例。"""
    device = ScriptedDevice(set(LOGIN_PAGE), punch_transitions())
    device.started_by_us = True
    shutdown_calls = []
    device.shutdown_instance = lambda timeout=20: shutdown_calls.append(1)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={"13800001111": "pw"},
        location={"latitude": 45, "longitude": 45},
        close_emulator_after=True,
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)
    assert flow.run() is True
    assert len(shutdown_calls) == 1


def test_no_close_when_switch_off(monkeypatch):
    device = ScriptedDevice(set(LOGIN_PAGE), punch_transitions())
    device.started_by_us = True
    shutdown_calls = []
    device.shutdown_instance = lambda timeout=20: shutdown_calls.append(1)
    flow = SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={"13800001111": "pw"},
        location={"latitude": 45, "longitude": 45},
        close_emulator_after=False,
        on_account=lambda *a: None,
        on_run=lambda *a: None,
    )
    monkeypatch.setattr(signup, "create_device", lambda *a, **k: device)
    assert flow.run() is True
    assert shutdown_calls == []


# ---------- 「账号已失效」弹窗（首次打开 App 时最多一次） ----------


def _bare_flow(**kwargs) -> SignupFlow:
    return SignupFlow(
        serial="s",
        emulator_path="C:/MuMu",
        emulator_num="0",
        users={},
        location={"latitude": 45, "longitude": 45},
        on_account=lambda *a: None,
        on_run=lambda *a: None,
        **kwargs,
    )


def test_expired_popup_watcher_dismisses_dialog(monkeypatch):
    """后台线程盯失效弹窗：出现即点「确定」，点到即收工。"""
    monkeypatch.setattr(signup, "EXPIRED_WATCH_INTERVAL", 0.01)
    transitions = {("click", CONFIRM_BUTTON): goto(LOGIN_BUTTON)}
    device = ScriptedDevice({signup.EXPIRED_HINT, CONFIRM_BUTTON}, transitions)
    flow = _bare_flow()

    flow._start_expired_watcher(device)
    thread = flow._expired_thread
    thread.join(2.0)

    assert ("click", CONFIRM_BUTTON) in device.calls
    assert not thread.is_alive()
    flow._stop_expired_watcher()


def test_enter_login_page_recovers_from_blocking_expired_dialog():
    """点「我的」后弹失效弹窗、「设置」永不出现 → 不中止整轮，关弹窗回登录页。"""
    transitions = {
        ("click", MINE_TAB): goto(signup.EXPIRED_HINT, CONFIRM_BUTTON),
        ("click", CONFIRM_BUTTON): goto(LOGIN_BUTTON),
    }
    device = ScriptedDevice({MINE_TAB}, transitions)
    flow = _bare_flow()

    flow._enter_login_page(device)  # 不抛异常即为通过

    assert ("click", CONFIRM_BUTTON) in device.calls
    assert LOGIN_BUTTON in device.screen


def test_watcher_started_once_at_app_launch_and_stopped(monkeypatch):
    device, flow, _, _ = make_flow(monkeypatch, set(LOGIN_PAGE), punch_transitions())
    starts: list = []
    real = SignupFlow._start_expired_watcher  # noqa: SLF001

    def spy(self, dev):
        starts.append(dev)
        return real(self, dev)

    monkeypatch.setattr(SignupFlow, "_start_expired_watcher", spy)
    assert flow.run() is True

    assert len(starts) == 1  # App 启动时只开一次
    assert flow._expired_thread is None  # 流程结束已收口


def test_scroll_up_is_fast_swipe():
    """设置页上滑 0.2s（快滑，避免被识别成拖拽）。"""
    assert signup.SCROLL_UP[-1] == 0.2


# ---------- 遮挡弹窗：dump 只返回最上层窗口，底层控件整体"消失" ----------


def test_dismiss_popup_clicks_confirm_then_agree():
    """先优先「确定」，没有则退而点「同意并继续」（降级为普通遮挡弹窗）。"""
    transitions = {("click", CONFIRM_BUTTON): goto(LOGIN_BUTTON)}
    device = ScriptedDevice({CONFIRM_BUTTON}, transitions)
    _bare_flow()._dismiss_popup(device)
    assert ("click", CONFIRM_BUTTON) in device.calls

    agree = ScriptedDevice(
        {AGREE_BUTTON}, {("click", AGREE_BUTTON): goto(LOGIN_BUTTON)}
    )
    _bare_flow()._dismiss_popup(agree)
    assert ("click", AGREE_BUTTON) in agree.calls


def test_enter_login_page_clears_blocking_privacy_dialog():
    """服务协议弹窗盖住登录页时 dump 里只有弹窗节点 → 先关弹窗，再找到登录页。"""
    transitions = {("click", AGREE_BUTTON): goto(LOGIN_BUTTON)}
    device = ScriptedDevice({AGREE_BUTTON}, transitions)  # 只看得见弹窗
    flow = _bare_flow()

    flow._enter_login_page(device)  # 不抛异常即为通过

    assert ("click", AGREE_BUTTON) in device.calls
    assert LOGIN_BUTTON in device.screen


def test_enter_login_page_clears_blocking_expired_dialog():
    """失效弹窗盖住登录页（dump 只剩弹窗）→ 先关弹窗，再找到登录页。"""
    transitions = {("click", CONFIRM_BUTTON): goto(LOGIN_BUTTON)}
    device = ScriptedDevice({signup.EXPIRED_HINT, CONFIRM_BUTTON}, transitions)
    flow = _bare_flow()

    flow._enter_login_page(device)

    assert ("click", CONFIRM_BUTTON) in device.calls
    assert LOGIN_BUTTON in device.screen


def _dialog_blocked_home_transitions():
    """点「登录」后打卡页被「确定」弹窗遮住；关掉它才露出打卡元素。

    登出流程里的「确定」是另一个弹窗（文案相同），用计数区分。
    """
    confirms = {"n": 0}

    def on_confirm(device):
        confirms["n"] += 1
        if confirms["n"] == 1:
            goto(*PUNCH_PAGE)(device)  # 关掉遮挡弹窗 → 打卡页露出
        else:
            goto(*LOGIN_PAGE)(device)  # 退出登录的确认

    return {
        ("click", LOGIN_BUTTON): goto(CONFIRM_BUTTON),  # 主页已渲染，但被弹窗盖住
        ("click", CONFIRM_BUTTON): on_confirm,
        ("tap_ratio", signup.POPUP_CLOSE_X_RATIO, signup.POPUP_CLOSE_Y_RATIO): goto(
            *PUNCH_PAGE
        ),
        ("click", MINE_TAB): goto(SETTINGS_ITEM),
        ("swipe",): lambda d: d.screen.add(LOGOUT_ITEM),
        ("click", LOGOUT_ITEM): goto(CONFIRM_BUTTON),
    }


def test_attendance_wait_clears_blocking_dialog(monkeypatch):
    """等打卡页时被弹窗遮挡必须自愈：它在屏幕上，但 dump 只返回最上层窗口。

    真机故障形态：点「登录」后冒出弹窗 → 底层主页控件在层级里整体消失 →
    等到超时才报错。修复后等待期间每轮先清遮挡弹窗。
    """
    device, flow, account_events, _ = make_flow(
        monkeypatch, set(LOGIN_PAGE), _dialog_blocked_home_transitions()
    )

    assert flow.run() is True

    assert ("click", CONFIRM_BUTTON) in device.calls  # 遮挡弹窗被关掉
    assert all(state != "failed" for _, state, _ in account_events)


def test_enter_home_timeout_is_a_budget_not_a_fixed_wait():
    """等待打卡页的预算够宽（成功即返回，慢态不会误判超时）。"""
    assert signup.ENTER_HOME_TIMEOUT >= 30


def test_popup_selectors_do_not_lock_widget_class():
    """弹窗按钮不能锁死控件类别。

    实机复现：模拟器上另一个 App 的协议弹窗按钮是 android.widget.Button，
    原来的 //android.widget.TextView[@text='同意并继续'] 直接判否 → 弹窗关不掉；
    uiautomator 的 dump 只返回最上层窗口，于是底层得力 App 的控件整层"消失"，
    程序一路等到「120 秒内未能进入登录页」。
    """
    for selector in (signup.CONFIRM_BUTTON, signup.AGREE_BUTTON):
        assert "android.widget." not in selector, f"弹窗按钮锁了控件类别: {selector}"
        assert "@text=" in selector, selector
