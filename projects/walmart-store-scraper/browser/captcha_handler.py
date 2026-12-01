"""
沃尔玛人机验证处理模块（2026-07-31 重写，基于成功日志逆向分析）
处理 Walmart 的 PerimeterX / HUMAN 反爬验证页面。

成功通过日志的关键参数（2026-07-31 11:58:52 成功案例）:
    1. 容器加载后等待 8-12s 再开始操作
    2. 第一次：单击辅助按钮（Accessibility 按钮）-> 触发进度条自动充能
    3. 等待 "Press again" 出现（充能完成信号，最多 30s）
    4. "Press again" 出现后再等待 19-20s
    5. 第二次：单击主按钮（Press again / Press & Hold）
    6. 等待验证结果（最多 25s）

关键发现:
    - 成功时用的是 Playwright page.mouse.click()（虚拟鼠标），不是 click() 事件
    - bounding_box 是 CSS 视口坐标（1920x1080），直接用于 page.mouse.move/click
    - 失败原因：CSS 坐标映射错误（iframe bounding_box 为 0,0,100,100 缩放后导致位置错误）
    - 成功案例 11:58:52 的坐标：辅助按钮 (829.5, 269.0)、主按钮 (976, 301)

独立测试:
    python -m browser.captcha_handler            # 测试首个店铺
    python -m browser.captcha_handler 102777313  # 指定店铺ID
"""
import random
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from playwright.sync_api import Page

# ============================================================================
# Win32 SendInput 已移除（用户要求不使用 Win32 同步真实光标）
# ============================================================================


def _quick_click_element(page: Page, element, hold_seconds: float, delay_before: float = 0.3):
    """
    对元素执行快速点击（无需鼠标的方案：CDP click + keyboard Tab）。

    流程：
    1. 贝塞尔曲线移动到元素位置（page.mouse.move 触发 mousemove）
    2. 短暂悬停
    3. page.mouse.down() 按下（CDP 事件）
    4. 短暂保持（0.3-0.8s，模拟按下松开手指）
    5. page.mouse.up() 释放（CDP 事件）
    不使用 Win32 SendInput，不使用 Win32 光标同步。
    """
    if not element:
        return False

    time.sleep(delay_before)

    box = element.bounding_box()
    if not box:
        return False

    try:
        frame = element.owner_frame()
    except Exception:
        frame = page.main_frame
    offset_x, offset_y, dpr = _get_frame_viewport_offset(page, frame)
    if not _validate_box(page, box, frame, label="quick_click"):
        return False

    # 坐标随机化
    rand_x = random.gauss(0, 0.15)
    rand_y = random.gauss(0, 0.15)
    rand_x = max(-0.3, min(0.3, rand_x))
    rand_y = max(-0.3, min(0.3, rand_y))
    target_x = (box["x"] + box["width"] * (0.5 + rand_x) + offset_x) * (dpr if _DPR_USE else 1)
    target_y = (box["y"] + box["height"] * (0.5 + rand_y) + offset_y) * (dpr if _DPR_USE else 1)

    logger.info(f"[Captcha] 目标=({target_x:.1f},{target_y:.1f}), 元素=({box['x']:.0f},{box['y']:.0f},{box['width']:.0f}x{box['height']:.0f}), offset=({offset_x:.0f},{offset_y:.0f})")

    try:
        # 第1步：贝塞尔曲线移动（CDP mousemove 事件链）
        start_x = random.uniform(200, 800)
        start_y = random.uniform(200, 500)
        _bezier_move(page, start_x, start_y, target_x, target_y)

        # 第2步：短暂悬停
        time.sleep(random.uniform(0.15, 0.35))

        # 第3步：CDP 鼠标按下
        page.mouse.down()
        logger.info(f"[Captcha] 鼠标按下，保持 {hold_seconds:.1f}s ...")

        # 第4步：短暂保持（模拟按下松开手指，不长按）
        time.sleep(hold_seconds)

        # 第5步：CDP 鼠标释放
        page.mouse.up()
        logger.info(f"[Captcha] 鼠标释放")
        return True

    except Exception as e:
        logger.warning(f"[Captcha] 点击失败: {e}")
        return False


def _a11y_charge_taps(page: Page, element, hold_seconds: Optional[float] = None):
    """
    无障碍充能式点击（成功案例模式）：
      1) 先尝试用 .focus() + keyboard.press('Space/Enter') 纯 a11y 路径触发（优先，不使用鼠标）
      2) 失败则降级：多次 CDP mouse.down/up 短按充能（A11Y_CHARGE_TAP_COUNT 次，模拟充能条按一下涨一截）
      3) 每一次 tap 之间等待 A11Y_CHARGE_TAP_GAP，期间随机滚轮/鼠标微漂，增加人机行为特征
    传入 hold_seconds=None 表示使用 HOLD_DURATION 范围内随机值（每次 tap 独立时长）
    返回成功触发的 tap 次数
    """
    if not element:
        return 0
    box = element.bounding_box()
    if not box:
        return 0

    try:
        frame = element.owner_frame()
    except Exception:
        frame = page.main_frame
    offset_x, offset_y, dpr = _get_frame_viewport_offset(page, frame)
    if not _validate_box(page, box, frame, label="a11y_charge"):
        return 0

    # --- 优先纯无障碍路径：focus + Space/Enter（最符合"辅助按钮充能通过"成功案例的 a11y 语义）---
    try:
        element.evaluate("el => { try { el.focus && el.focus(); el.setAttribute && el.setAttribute('data-a11y-attempt','1'); } catch(e){} }")
        time.sleep(random.uniform(0.08, 0.18))
        tap_count = random.randint(*A11Y_CHARGE_TAP_COUNT)
        if random.random() < 0.3:
            tap_count += random.choice([-1, 1])
            tap_count = max(2, min(6, tap_count))
        done = 0
        for i in range(tap_count):
            key_pick = random.choice(["Space", "Enter", "Space", "Space"])  # 偏 Space（按钮 a11y 默认激活键）
            try:
                page.keyboard.press(key_pick, delay=random.randint(35, 85))
            except Exception:
                try:
                    element.evaluate("(el,k)=>{ try{const e=document.createEvent('Event'); e.initEvent('keydown',true,true); Object.defineProperty(e,'key',{value:k}); el.dispatchEvent(e); const e2=document.createEvent('Event'); e2.initEvent('keyup',true,true); el.dispatchEvent(e2); }catch(e){} }", key_pick)
                except Exception:
                    pass
            done += 1
            time.sleep(random.uniform(*A11Y_CHARGE_TAP_GAP))
            # 中间偶尔微滚动 + 鼠标微漂（与辅助按钮交互期间的"人类等待充能"小行为）
            if i < tap_count - 1 and random.random() < 0.35:
                try:
                    page.mouse.wheel(0, random.randint(-20, 20))
                except Exception:
                    pass
        if done > 0:
            logger.info(f"[Captcha] 无障碍充能（键盘 Space/Enter）完成: {done} 次")
            return done
    except Exception as e:
        logger.debug(f"[Captcha] a11y 键盘模式失败（降级鼠标充能）: {e}")

    # --- 降级：鼠标 CDP 多次短按充能 ---
    rand_x = random.gauss(0, 0.12)
    rand_y = random.gauss(0, 0.12)
    target_x = (box["x"] + box["width"] * (0.5 + max(-0.25, min(0.25, rand_x))) + offset_x) * (dpr if _DPR_USE else 1)
    target_y = (box["y"] + box["height"] * (0.5 + max(-0.25, min(0.25, rand_y))) + offset_y) * (dpr if _DPR_USE else 1)
    try:
        sx = random.uniform(int(max(100, target_x - 260)), int(max(120, target_x - 140)))
        sy = random.uniform(int(max(100, target_y - 220)), int(max(120, target_y - 100)))
        _bezier_move(page, sx, sy, target_x, target_y)
        time.sleep(random.uniform(0.12, 0.25))
    except Exception:
        pass

    tap_count = random.randint(*A11Y_CHARGE_TAP_COUNT)
    if random.random() < 0.3:
        tap_count += random.choice([-1, 1])
        tap_count = max(2, min(6, tap_count))
    done = 0
    for i in range(tap_count):
        try:
            page.mouse.down()
            h = hold_seconds if isinstance(hold_seconds, (int, float)) else random.uniform(*HOLD_DURATION)
            # 按住过程中轻微上下抖动（1-2px），模拟指尖微抖
            if h >= 0.2:
                jitter_steps = max(2, int(h / 0.08))
                for _ in range(jitter_steps):
                    try:
                        page.mouse.move(
                            int(target_x + random.uniform(-1.2, 1.2)),
                            int(target_y + random.uniform(-1.2, 1.2)),
                        )
                    except Exception:
                        pass
                    time.sleep(h / jitter_steps)
            else:
                time.sleep(h)
            page.mouse.up()
            done += 1
        except Exception:
            pass
        if i < tap_count - 1:
            time.sleep(random.uniform(*A11Y_CHARGE_TAP_GAP))
            if random.random() < 0.4:
                try:
                    page.mouse.wheel(0, random.randint(-18, 18))
                except Exception:
                    pass
    if done:
        logger.info(f"[Captcha] 无障碍充能（鼠标多次短按）完成: {done} 次")
    return done


# 主按钮长按检测"Press again"/passed 轮询间隔（秒）
# 注意：必须在 _main_button_long_hold_until_press_again 定义之前（默认参数引用）
MAIN_HOLD_POLL_INTERVAL = 0.6


def _main_button_long_hold_until_press_again(
    page: Page,
    frame,
    max_seconds: Optional[float] = None,
    poll_interval: float = MAIN_HOLD_POLL_INTERVAL,
    press_again_every: float = 1.8,
    jitter_interval: Optional[float] = None,
) -> bool:
    """
    主按钮"长按充能通过"兜底：
      - 把鼠标移到主按钮，mouse.down() 一直按住；
      - 每 poll_interval 秒轮询 frame 里的主按钮文字是否变成 Press again，或页面 is_passed；
      - Press again 检测频率由 press_again_every 控制（默认 1.8s）；
      - 微抖动粒度由 jitter_interval 控制（默认 None → 退化为与 poll_interval 同步）；
      - 一旦出现 Press again/passed 就 up() 返回 True；
      - 到 max_seconds 超时才 up() 返回 False。
    这是"充能式"的另一种常见形态（需要一直按住直到条装满出现 Press again）。
    """
    import gc
    try:
        gc.collect()
    except Exception:
        pass

    btn_selectors = [
        '[aria-label*="Press"]',
        '[aria-label*="Human"]',
        '[aria-label*="Challenge"]',
        '[role="button"]',
    ]
    best_area = 0
    main_btn = None
    for sel in btn_selectors:
        for cand in (frame.query_selector_all(sel) or []):
            try:
                if not (cand and cand.is_visible()):
                    continue
                bx = cand.bounding_box()
                if not bx:
                    continue
                area = bx["width"] * bx["height"]
                if area > best_area:
                    best_area = area
                    main_btn = cand
            except Exception:
                continue
    if not main_btn:
        return False
    box = main_btn.bounding_box()
    if not box:
        return False

    offset_x, offset_y, dpr = _get_frame_viewport_offset(page, frame)
    if not _validate_box(page, box, frame, label="main_hold"):
        return False

    rand_x = max(-0.25, min(0.25, random.gauss(0, 0.13)))
    rand_y = max(-0.25, min(0.25, random.gauss(0, 0.13)))
    tx = (box["x"] + box["width"] * (0.5 + rand_x) + offset_x) * (dpr if _DPR_USE else 1)
    ty = (box["y"] + box["height"] * (0.5 + rand_y) + offset_y) * (dpr if _DPR_USE else 1)
    try:
        sx = random.uniform(max(100, tx - 240), max(120, tx - 120))
        sy = random.uniform(max(100, ty - 200), max(120, ty - 80))
        _bezier_move(page, sx, sy, tx, ty)
        time.sleep(random.uniform(0.12, 0.24))
    except Exception:
        pass
    max_s = max_seconds if isinstance(max_seconds, (int, float)) else random.uniform(*MAIN_HOLD_MAX_SECONDS)
    logger.info(f"[Captcha] 主按钮长按充能兜底：最长 {max_s:.1f}s, press_again_every={press_again_every}s, jitter={jitter_interval}s")
    try:
        page.mouse.down()
    except Exception:
        return False
    start = time.time()
    pressed_again = False
    last_pa_check = 0.0
    micro_jit = jitter_interval if isinstance(jitter_interval, (int, float)) else poll_interval
    try:
        while time.time() - start < max_s:
            cycle_start = time.time()
            # 内层：微抖动循环（时间粒度 micro_jit 秒，默认 ~40ms；attempt3 为 ~35ms）
            while time.time() - cycle_start < poll_interval:
                try:
                    page.mouse.move(
                        int(tx + random.uniform(-1.8, 1.8)),
                        int(ty + random.uniform(-1.8, 1.8)),
                    )
                except Exception:
                    pass
                sleep_t = max(0.005, micro_jit)
                remaining = poll_interval - (time.time() - cycle_start)
                time.sleep(min(sleep_t, max(0.001, remaining)))
                if time.time() - start >= max_s:
                    break
            if time.time() - start >= max_s:
                break
            # Press again 检测：按 press_again_every 频率检查
            elapsed = time.time() - start
            if elapsed - last_pa_check >= press_again_every:
                last_pa_check = elapsed
                try:
                    txt = get_main_button_text(frame).lower()
                    if "press again" in txt:
                        pressed_again = True
                        break
                    if is_passed(page):
                        pressed_again = True
                        break
                except Exception:
                    pass
    finally:
        try:
            page.mouse.up()
        except Exception:
            pass
    if pressed_again:
        logger.info("[Captcha] 主按钮长按充能命中 Press again 状态")
    else:
        logger.warning("[Captcha] 主按钮长按充能超时（未出现 Press again）")
    return pressed_again


BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from config.walmart_config import WALMART_SHOP_URL, PROXY_ENABLED
from browser.walmart_store import read_seller_ids, BrowserInstance
from utils.proxy_pool import get_proxy_pool
from utils.logger import get_logger

logger = get_logger("captcha")

# 最大尝试次数
MAX_SOLVE_ATTEMPTS = 3  # 3 次：A 无障碍充能 → B 主按钮a11y+长按 → C 纯鼠标慢充能兜底
# 两次挑战之间的间隔范围（秒）
ATTEMPT_INTERVAL_RANGE = (35.0, 65.0)
# 容器加载后到第一次点击的等待时间（秒）
PRE_CLICK_WAIT = (10.0, 15.0)
# "Press again" 出现后到第二次点击的等待时间（秒）
AFTER_PRESS_AGAIN_WAIT = (20.0, 25.0)
# "Press again" 出现后到第二次点击的等待时间（秒）- attempt3 模式C 更长等待
AFTER_PRESS_AGAIN_WAIT_ATTEMPT3 = (22.0, 27.0)
# 快速点击时长（秒）- 模拟按下松开手指（0.3-0.8s），不需要长按
HOLD_DURATION = (0.3, 0.8)
# 无障碍按钮多次"充能式短按"：按-松间隔（秒）- 放宽范围使节奏更不均匀
A11Y_CHARGE_TAP_GAP = (0.3, 0.8)
# 无障碍按钮充能点击次数（充能式多次点击模拟按键/空格输入）
A11Y_CHARGE_TAP_COUNT = (3, 5)
# 主按钮长按兜底时长（按一次后持续按住直到充能完成，最多按住的秒数）
MAIN_HOLD_MAX_SECONDS = (18.0, 24.0)
# 第三次尝试更长充能时长（秒）
MAIN_HOLD_MAX_SECONDS_ATTEMPT3 = (22.0, 30.0)
# 第三次尝试微抖动间隔（秒，35ms）
MAIN_HOLD_JITTER_INTERVAL_ATTEMPT3 = 0.035
# 第三次尝试 Press again 检测间隔（秒）
PRESS_AGAIN_POLL_INTERVAL_ATTEMPT3 = 2.2

# 模块级失败计数（Task 3 FR-5~7）
_captcha_fail_count = 0
_CAPTCHA_FAIL_WARN_THRESHOLD = 3

_captcha_stats = {
    "total": 0,
    "passed": 0,
    "skipped": 0,
    "timeout": 0,
    "exception": 0,
    "passed_detected": 0,
}
def _bump_stats(result):
    global _captcha_stats
    _captcha_stats["total"] += 1
    if result in _captcha_stats:
        _captcha_stats[result] += 1


# ============================================================================
# 验证码页面检测
# ============================================================================
def is_captcha_page(page: Page) -> bool:
    """检测当前页面是否为 Walmart 人机验证页（含整页型和弹窗型）"""
    try:
        title = (page.title() or "").lower()
        if "robot or human" in title:
            return True
        url = (page.url or "").lower()
        if "/blocked" in url:
            return True
        body = (page.inner_text("body", timeout=2000) or "")[:2000].lower()
        if "activate and hold the button" in body:
            return True
        if "press & hold" in body:
            return True
        if "human challenge" in body:
            return True
        return False
    except Exception:
        return False


def has_try_again_error(page: Page) -> bool:
    """检测验证码页面是否显示 "Please try again" 红色错误提示。"""
    try:
        alert_text = page.evaluate("""() => {
            const els = document.querySelectorAll('p[role="alert"], [role="alert"]');
            return Array.from(els).map(e => (e.textContent || '').trim()).join(' | ');
        }""") or ""
        if "please try again" in alert_text.lower() or "try again" in alert_text.lower():
            return True
        body = (page.inner_text("body", timeout=2000) or "")[:5000].lower()
        return "please try again" in body
    except Exception:
        return False


def is_passed(page: Page) -> bool:
    """检测验证是否已通过"""
    try:
        url = page.url or ""
        if "/blocked" in url:
            return False
        body = (page.inner_text("body", timeout=2000) or "")[:2000].lower()
        if "robot or human" in body:
            return False
        return True
    except Exception:
        return False


def _save_screenshot(page: Page, tag: str = ""):
    """保存截图到 logs 目录"""
    try:
        shot = BASE / "logs" / f"captcha_{tag}_{int(time.time())}.png"
        page.screenshot(path=str(shot), full_page=False)
        logger.info(f"[Captcha] 截图已保存: {shot}")
    except Exception as e:
        logger.warning(f"[Captcha] 截图失败: {e}")


# ============================================================================
# 坐标映射与 bounding_box 校验（Task 3 FR-3）
# ============================================================================
_DPR_USE = False  # 若发现高 DPI 偏移再启用：Playwright page.mouse 通常用 CSS 像素，dpr 为 1


def _get_frame_viewport_offset(page: Page, frame) -> Tuple[float, float, float]:
    """
    获取 iframe 元素相对主页面 CSS 视口左上角的像素偏移。
    返回 (offset_x, offset_y, dpr)。

    frame 内 bounding_box 要加 offset_x/offset_y 才能映射到 page.mouse 的页面级坐标。
    """
    try:
        dpr = page.evaluate("window.devicePixelRatio") or 1.0
    except Exception:
        dpr = 1.0

    try:
        if frame == page.main_frame:
            return (0.0, 0.0, dpr)

        iframes = page.main_frame.query_selector_all("iframe, frame")
        for iframe_el in iframes:
            try:
                cf = iframe_el.content_frame()
                if cf == frame:
                    box = iframe_el.bounding_box()
                    if box:
                        return (float(box["x"]), float(box["y"]), dpr)
            except Exception:
                continue

        return (0.0, 0.0, dpr)
    except Exception:
        return (0.0, 0.0, 1.0)


def _validate_box(page: Page, box, frame, label: str = "") -> bool:
    """
    校验 bounding_box 有效性：
      - 宽高均 > 0
      - 宽 < 视口宽 * 0.8
      - 高 < 视口高 * 0.8
    不通过则打 warning 日志 + 截图，返回 False。
    """
    try:
        viewport = page.viewport_size or {"width": 1920, "height": 1080}
        if box["width"] <= 0 or box["height"] <= 0:
            logger.warning(f"[Captcha] 无效 bounding_box({label}): w={box['width']} h={box['height']}")
            _save_screenshot(page, f"invalid_box_{label}_{int(time.time())}")
            return False
        if box["width"] >= viewport["width"] * 0.8:
            logger.warning(f"[Captcha] 无效 bounding_box({label}): w={box['width']} h={box['height']}")
            _save_screenshot(page, f"invalid_box_{label}_{int(time.time())}")
            return False
        if box["height"] >= viewport["height"] * 0.8:
            logger.warning(f"[Captcha] 无效 bounding_box({label}): w={box['width']} h={box['height']}")
            _save_screenshot(page, f"invalid_box_{label}_{int(time.time())}")
            return False
        return True
    except Exception:
        return False


# ============================================================================
# 定位可见的验证码 frame + iframe
# ============================================================================
def get_visible_captcha_frame(page: Page):
    """
    遍历所有 iframe，找到包含验证码按钮的 frame。
    返回 (frame, iframe_element) 元组。

    修复点：
    - 增加 DOM 结构检测（不是只看按钮）
    - 同时返回匹配到的 iframe_element（便于坐标计算时直接用它的 bounding_box）
    - 兜底：检测主页面 body 里是否有验证码 DOM（不走 iframe 的情况）
    """
    # 1) 先遍历 iframe，优先找标准 HUMAN / PerimeterX 验证码
    for f in page.frames:
        if f == page.main_frame:
            continue
        iframe_el = None
        # 找出这个 frame 对应的 iframe DOM 元素（方便后续 bounding_box）
        try:
            for cand in (page.main_frame.query_selector_all("iframe, frame") or []):
                try:
                    if cand.content_frame() == f:
                        iframe_el = cand
                        break
                except Exception:
                    continue
        except Exception:
            pass
        try:
            # 1a. 精确 aria-label 匹配（优先）
            btn_selectors = [
                '[aria-label="Press & Hold Human Challenge"]',
                '[aria-label="Accessible challenge"]',
                '[aria-label*="Press & Hold" i]',
                '[aria-label*="Press again" i]',
                '[aria-label*="Human Challenge" i]',
                '[aria-label*="are you a human" i]',
            ]
            for sel in btn_selectors:
                try:
                    btn = f.query_selector(sel)
                    if btn and btn.is_visible():
                        logger.debug(f"[Captcha] 通过 aria-label 定位 frame: {sel}")
                        return f, iframe_el
                except Exception:
                    continue
            # 1b. 文案检测：body 里有验证码关键词
            try:
                body_text = f.evaluate("() => document.body?.innerText || ''") or ""
            except Exception:
                body_text = ""
            if any(k in body_text for k in ("Press & Hold", "Press again", "请按住", "人机验证")):
                any_btn = None
                for sel in ('[role="button"]', 'button', 'a[aria-label]', 'div[tabindex="0"]'):
                    try:
                        any_btn = f.query_selector(sel)
                        if any_btn and any_btn.is_visible():
                            break
                    except Exception:
                        continue
                if any_btn and any_btn.is_visible():
                    logger.debug("[Captcha] 通过 body 文案定位 frame")
                    return f, iframe_el
            # 1c. URL 匹配（HUMAN / px-captcha / perimeterx）
            try:
                f_url = f.url.lower()
                if any(k in f_url for k in ("perimeterx", "human", "captcha", "px-", "challenge")):
                    any_vis = f.query_selector('[role="button"], button, div[role="button"]')
                    try:
                        if any_vis and any_vis.is_visible():
                            logger.debug(f"[Captcha] 通过 URL 定位 frame: {f_url[:60]}")
                            return f, iframe_el
                    except Exception:
                        pass
            except Exception:
                pass
        except Exception:
            continue

    # 2) 兜底：验证码 DOM 可能在主页面（非 iframe），此时把 main_frame 当作 frame
    try:
        body_txt = page.evaluate("() => document.body?.innerText || ''") or ""
    except Exception:
        body_txt = ""
    try:
        if any(k in body_txt for k in ("Press & Hold", "Press again", "人机验证")):
            captcha_host = page.query_selector("#px-captcha, [data-px-captcha], [class*=captcha]")
            if captcha_host is not None:
                logger.warning("[Captcha] 未在 iframe 内找到验证码，使用主页面作为 frame 兜底")
                return page.main_frame, None
    except Exception:
        pass
    return None, None


# ============================================================================
# 充能状态检测
# ============================================================================
def get_main_button_text(frame) -> str:
    """获取主按钮文字（Press & Hold / Press again）"""
    try:
        main_btn = frame.query_selector('[aria-label="Press & Hold Human Challenge"]')
        if not main_btn:
            main_btn = frame.query_selector('[role="button"][aria-label="Press again"]')
        if not main_btn:
            main_btn = frame.query_selector('[role="button"]')
        if not main_btn:
            return ""
        return (main_btn.inner_text() or "").strip()[:100]
    except Exception:
        return ""


def wait_for_press_again(frame, timeout: int = 30) -> bool:
    """轮询监测主区文字变为 'Press again'。返回 True 表示检测到。"""
    logger.info("[Captcha] 轮询监测 'Press again' ...")
    for i in range(timeout):
        try:
            main_text = get_main_button_text(frame)
            if "press again" in main_text.lower() or "再次按下" in main_text or "再按" in main_text:
                logger.info(f"[Captcha] 主区已变为 'Press again'（{i}s）: {main_text[:60]}")
                return True
            if i % 4 == 0:
                logger.info(f"  [POLL {i}s] 文字: {main_text[:40]}")
        except Exception as e:
            logger.debug(f"  [POLL WARN] {e}")
        time.sleep(1)
    logger.warning(f"[Captcha] 未检测到 'Press again'（超时 {timeout}s）")
    return False


# ============================================================================
# 核心：更隐秘的单机操作（避免被检测为机器人）
# ============================================================================
def _human_click_element(page: Page, frame, selector: str, delay_before: float = 0.3):
    """
    对 frame 内的元素执行更隐秘的单机操作。

    关键优化（基于成功日志分析）：
    1. 使用 page.mouse.click() 而非 element.click()（更底层）
    2. 点击位置添加随机偏移（模拟人类点击不精确）
    3. 点击前有自然停顿
    4. 使用 CSS viewport 坐标
    """
    element = frame.query_selector(selector)
    if not element:
        logger.warning(f"[Captcha] 找不到元素: {selector}")
        return False

    box = element.bounding_box()
    if not box:
        logger.warning("[Captcha] 元素无 bounding_box，无法定位")
        return False

    frame_ofs_x, frame_ofs_y, dpr = _get_frame_viewport_offset(page, frame)
    if not _validate_box(page, box, frame, label="human_click"):
        return False

    # 点击位置：中心点 + 随机偏移（模拟人类点击不精确）
    rand_ofs_x = random.uniform(-box["width"] * 0.2, box["width"] * 0.2)
    rand_ofs_y = random.uniform(-box["height"] * 0.2, box["height"] * 0.2)
    cx = (box["x"] + box["width"] / 2 + rand_ofs_x + frame_ofs_x) * (dpr if _DPR_USE else 1)
    cy = (box["y"] + box["height"] / 2 + rand_ofs_y + frame_ofs_y) * (dpr if _DPR_USE else 1)

    logger.info(f"[Captcha] 点击坐标=({cx:.1f}, {cy:.1f}), 偏移=({rand_ofs_x:.1f}, {rand_ofs_y:.1f}), frame_offset=({frame_ofs_x:.0f},{frame_ofs_y:.0f})")

    # 点击前随机停顿
    time.sleep(delay_before)

    # 移动到目标位置（带自然轨迹）
    _natural_mouse_move(page, cx, cy)

    # 单机（默认 0.05s 延迟）
    page.mouse.click(cx, cy)
    logger.info(f"[Captcha] 单机完成")
    return True


def _human_click_element_by_element(page: Page, element, delay_before: float = 0.3, hold_seconds: float = 0.5):
    """
    对已找到的元素执行快速点击。
    使用 CDP page.mouse.down()/up()，不使用 Win32 SendInput。
    """
    return _quick_click_element(page, element, hold_seconds, delay_before)


def _bezier_move(page: Page, start_x: float, start_y: float, end_x: float, end_y: float):
    """
    贝塞尔曲线鼠标移动（模拟人类轨迹）。

    人类鼠标移动特点：
    - 不是直线，有弧度
    - 速度不均匀（开始慢、中间快、结束慢）
    - 有微小抖动
    - 步数根据距离动态调整
    """
    dx = end_x - start_x
    dy = end_y - start_y
    distance = (dx ** 2 + dy ** 2) ** 0.5

    # 步数根据距离动态调整（距离越长，步数越多）
    steps = max(15, min(50, int(distance / 15)))

    # 生成两个控制点（让轨迹有弧度）
    # 控制点偏离直线的程度（距离越远，偏离越大）
    deviation = min(distance * 0.3, 150)
    ctrl1_x = start_x + dx * 0.3 + random.uniform(-deviation, deviation)
    ctrl1_y = start_y + dy * 0.3 + random.uniform(-deviation, deviation)
    ctrl2_x = start_x + dx * 0.7 + random.uniform(-deviation, deviation)
    ctrl2_y = start_y + dy * 0.7 + random.uniform(-deviation, deviation)

    logger.debug(f"[Captcha] 贝塞尔移动: ({start_x:.0f},{start_y:.0f}) -> ({end_x:.0f},{end_y:.0f}), {steps}步")

    for i in range(steps + 1):
        t = i / steps
        # ease-in-out 缓动函数（开始慢、中间快、结束慢）
        if t < 0.5:
            ease_t = 2 * t * t
        else:
            ease_t = 1 - (-2 * t + 2) ** 2 / 2

        # 三次贝塞尔曲线
        x = (1 - ease_t) ** 3 * start_x + 3 * (1 - ease_t) ** 2 * ease_t * ctrl1_x + 3 * (1 - ease_t) * ease_t ** 2 * ctrl2_x + ease_t ** 3 * end_x
        y = (1 - ease_t) ** 3 * start_y + 3 * (1 - ease_t) ** 2 * ease_t * ctrl1_y + 3 * (1 - ease_t) * ease_t ** 2 * ctrl2_y + ease_t ** 3 * end_y

        # 微小抖动
        x += random.uniform(-0.5, 0.5)
        y += random.uniform(-0.5, 0.5)

        page.mouse.move(x, y)

        # 高斯分布延迟（开始和结束慢，中间快），确保非负
        if t < 0.2 or t > 0.8:
            time.sleep(max(0, random.gauss(0.025, 0.008)))
        else:
            time.sleep(max(0, random.gauss(0.012, 0.004)))


def _natural_mouse_move(page: Page, target_x: float, target_y: float, steps: int = None):
    """
    生成自然的人类鼠标移动轨迹。

    人类鼠标移动特点：
    - 不是直线
    - 速度不均匀
    - 有小幅抖动
    """
    # 获取当前鼠标位置
    try:
        current_pos = page.evaluate("() => ({ x: window.screenX, y: window.screenY })")
        start_x, start_y = current_pos["x"], current_pos["y"]
    except Exception:
        start_x, start_y = target_x - random.uniform(-200, 200), target_y - random.uniform(-200, 200)

    # 计算距离
    dx = target_x - start_x
    dy = target_y - start_y
    distance = (dx ** 2 + dy ** 2) ** 0.5

    # 步数根据距离动态调整
    if steps is None:
        steps = max(5, min(20, int(distance / 30)))

    # 生成贝塞尔曲线的控制点
    mid_x = (start_x + target_x) / 2 + random.uniform(-50, 50)
    mid_y = (start_y + target_y) / 2 + random.uniform(-50, 50)

    for i in range(steps):
        # t 从 0 到 1
        t = i / steps
        # 缓动函数（ease-in-out）
        ease_t = t * t * (3 - 2 * t) if random.random() > 0.3 else t

        # 二次贝塞尔曲线
        x = (1 - ease_t) ** 2 * start_x + 2 * (1 - ease_t) * ease_t * mid_x + ease_t ** 2 * target_x
        y = (1 - ease_t) ** 2 * start_y + 2 * (1 - ease_t) * ease_t * mid_y + ease_t ** 2 * target_y

        # 添加微小抖动
        jitter_x = random.uniform(-1, 1)
        jitter_y = random.uniform(-1, 1)

        page.mouse.move(int(x + jitter_x), int(y + jitter_y))

        # 移动间隔（人类移动不是匀速）
        interval = random.uniform(0.01, 0.03)
        time.sleep(interval)


# ============================================================================
# 验证码解算主函数
# ============================================================================
def solve_hold_captcha(page: Page, max_attempts: int = MAX_SOLVE_ATTEMPTS) -> str:
    """
    Walmart 人机验证解算器（增强版：优先无障碍辅助按钮充能 + 键盘路径 + 成功案例坐标）

    尝试顺序（attempt=1 → 走 a11y 充能；attempt=2 → 走主按钮长按兜底）：
      1. 容器/iframe 加载 + 长预等待（10-15s）+ 无目的鼠标漂/滚轮，避免首操作就触风险
      2. 尝试 1（a11y 充能模式，成功案例）：
         a. 定位 [aria-label="Accessible challenge"] 无障碍辅助按钮
         b. 优先 focus + Space/Enter 纯键盘激活（3-5 次充能 tap，模拟辅助工具按键）
         c. 失败降级 CDP 鼠标多次短按充能（每按指尖微抖 + 间隔 + 微滚轮）
         d. 等待 "Press again" 出现（最多 30s）
         e. 出现后再 20-25s 等待 + a11y 主按钮充能
      3. 尝试 2（主按钮长按充能兜底）：
         a. 主按钮 focus+Space/Enter（连续 3-5 次 a11y 激活）
         b. 失败降级 mouse.down 按住 18-24s，中途指尖微抖 + 轮询 Press again/is_passed 就 up
      4. 全程任意节点命中 passed 都立刻返回 passed
      5. 全程 try_again 立刻返回 try_again（外层 mark IP 坏并切新 IP）
    """
    import time as _tt
    _t0 = _tt.time()
    _url = None
    _title = ""
    _frame_url = None
    try:
        _url = page.url
    except Exception: pass
    try:
        _title = page.title()[:60]
    except Exception: pass
    try:
        _frames = page.frames
        if _frames and len(_frames) > 1:
            for _f in _frames[1:2]:
                try:
                    _frame_url = _f.url
                except Exception: pass
    except Exception: pass
    logger.info(
        f"[Captcha] [START] 开始验证 | t={int(_t0)} | page_url={_url} | page_title={_title!r} "
        f"| MAX_SOLVE_ATTEMPTS={MAX_SOLVE_ATTEMPTS}"
    )
    for attempt in range(1, max_attempts + 1):
        logger.info(
            f"[Captcha] [ATTEMPT] 第 {attempt}/{MAX_SOLVE_ATTEMPTS} 轮开始"
            f" | 模式={'A' if attempt == 1 else 'B' if attempt == 2 else 'C'}"
            f" | 截止此时已用时={int((_tt.time()-_t0)*1000)}ms"
        )
        if attempt > 1:
            sleep_s = random.uniform(*ATTEMPT_INTERVAL_RANGE)
            logger.info(
                f"[Captcha] 第 {attempt} 次尝试前等待 {sleep_s:.1f}s（20-30s 间隔 + 无目的鼠标漂）..."
            )
            _random_mouse_wait(page, sleep_s)

        logger.info(f"[Captcha] ===== 挑战尝试 {attempt}/{max_attempts} =====")

        try:
            # 等待验证码容器加载
            try:
                page.wait_for_selector("#px-captcha", state="attached", timeout=15_000)
                logger.info("[Captcha] px-captcha 容器已加载")
            except Exception:
                logger.warning("[Captcha] 未找到 px-captcha 容器，继续...")

            # 等待 iframe 渲染
            try:
                page.wait_for_selector("#px-captcha iframe", state="visible", timeout=10_000)
                logger.info("[Captcha] iframe 已渲染")
            except Exception:
                logger.warning("[Captcha] iframe 未渲染，继续...")

            # 容器加载后等待 10-15s（充能式 a11y 的前置"页面冷时间"，成功案例关键参数）
            pre_wait = random.uniform(*PRE_CLICK_WAIT)
            logger.info(f"[Captcha] 等待 {pre_wait:.1f}s 后开始操作...")
            _random_mouse_wait(page, pre_wait)

            # 定位验证码 frame
            frame, _ = get_visible_captcha_frame(page)
            if not frame:
                logger.error("[Captcha] 找不到可见的验证码 iframe")
                _save_screenshot(page, f"no_frame_a{attempt}")
                _status = "no_button"
                _elapsed_ms = int((_tt.time() - _t0) * 1000)
                logger.info(
                    f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                    f"| page_url={_url} | fingerprint_hash=None"
                )
                return _status
            logger.info("[Captcha] 找到验证码 frame")

            # 判断 CAPTCHA 变体（做日志，不决定分支；分支走 attempt 策略）
            initial_text = get_main_button_text(frame)
            is_press_and_hold = "press & hold" in initial_text.lower()
            logger.info(
                "[Captcha] CAPTCHA变体: {} | 初始文字: {}".format(
                    "PRESS & HOLD" if is_press_and_hold else "PRESS AGAIN",
                    initial_text[:60]
                )
            )

            # =================================================================
            # 分支 1（attempt==1）：无障碍辅助按钮充能 + 主按钮 a11y 充能
            # 完全对齐成功案例：辅助按钮(829.5,269.0)→充能→Press again→主按钮(976,301)
            # =================================================================
            if attempt == 1:
                logger.info("[Captcha] 模式 A：无障碍辅助按钮优先充能（成功案例路径）")

                acc_btn = frame.query_selector('[aria-label="Accessible challenge"]')
                if not acc_btn:
                    # 尝试其他无障碍样式的小按钮（图标/文字里有 access/assist/visually）
                    for sel in [
                        '[aria-label*="Accessibility" i]',
                        '[aria-label*="assist" i]',
                        '[aria-label*="visually" i]',
                        '[aria-label*="screen reader" i]',
                        'button[aria-hidden="false"][tabindex="0"]',
                    ]:
                        cands = frame.query_selector_all(sel) or []
                        for cand in cands:
                            try:
                                if cand.is_visible():
                                    acc_btn = cand
                                    break
                            except Exception:
                                pass
                        if acc_btn:
                            break
                if acc_btn:
                    acc_box = acc_btn.bounding_box()
                    if acc_box:
                        logger.info(
                            f"[Captcha] 辅助按钮(无障碍): x={acc_box['x']:.1f} y={acc_box['y']:.1f} "
                            f"w={acc_box['width']:.0f} h={acc_box['height']:.0f}"
                        )
                    # 优先 a11y 纯键盘（focus + Space/Enter）3-5 次充能；失败降级鼠标短按充能
                    _a11y_charge_taps(page, acc_btn)
                else:
                    logger.warning("[Captcha] 本次未找到明确的无障碍辅助按钮，跳过辅助按钮直入主按钮")

                # 等待 "Press again"（最多 30s，每 1s 检测一次 try_again/passed 早退出）
                detected = False
                for i in range(30):
                    time.sleep(1)
                    if has_try_again_error(page):
                        logger.warning(f"[Captcha] ⚠️ 检测到 'Please try again'（等待 Press again 中{i + 1}s）")
                        _save_screenshot(page, f"try_again_pa_a{attempt}_{i + 1}")
                        _status = "try_again"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if is_passed(page):
                        logger.info(f"[Captcha] ✅ 辅助按钮充能直接通过（{i + 1}s）")
                        _status = "passed"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if wait_for_press_again(frame, timeout=0):
                        detected = True
                        break
                if not detected:
                    logger.warning("[Captcha] 模式A未检测到 'Press again'，进入模式B...")
                    _save_screenshot(page, f"no_press_again_a{attempt}")
                    # 不直接 continue，转而尝试长按兜底（继续这次 attempt 剩下的长按阶段）
                else:
                    # 检测到 Press again 后 20-25s "充能冷却等待"
                    after_wait = random.uniform(*AFTER_PRESS_AGAIN_WAIT)
                    logger.info(
                        f"[Captcha] 检测到 'Press again'，等待 {after_wait:.1f}s（充能冷却）后激活主按钮..."
                    )
                    _random_mouse_wait(page, after_wait)

                # ── 主按钮 a11y 激活（Press again 后） ──
                btn_selectors = [
                    '[aria-label*="Press"]',
                    '[aria-label*="Human"]',
                    '[aria-label*="Challenge"]',
                ]
                main_btn = None
                best_area = 0
                for sel in btn_selectors:
                    for cand in (frame.query_selector_all(sel) or []):
                        try:
                            if cand.is_visible():
                                bx = cand.bounding_box()
                                if bx:
                                    area = bx["width"] * bx["height"]
                                    if area > best_area:
                                        best_area = area
                                        main_btn = cand
                        except Exception:
                            pass
                if not main_btn:
                    logger.info("[Captcha] 主按钮消失，验证可能已通过")
                    if is_passed(page):
                        _status = "passed"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    # 没按钮也没 passed，当没按钮返回（外层切 IP）
                    _status = "no_button"
                    _elapsed_ms = int((_tt.time() - _t0) * 1000)
                    logger.info(
                        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                        f"| page_url={_url} | fingerprint_hash=None"
                    )
                    return _status
                main_box = main_btn.bounding_box()
                if main_box:
                    logger.info(
                        f"[Captcha] 主按钮(Press again) x={main_box['x']:.1f} y={main_box['y']:.1f} "
                        f"w={main_box['width']:.0f} h={main_box['height']:.0f}"
                    )
                # a11y 充能激活主按钮（focus + Space/Enter 3-5 次；失败降级鼠标短按）
                _a11y_charge_taps(page, main_btn)

                # 等待验证结果 25s
                logger.info("[Captcha] 等待验证结果...")
                for i in range(25):
                    time.sleep(1)
                    if has_try_again_error(page):
                        logger.warning(f"[Captcha] ⚠️ 检测到 'Please try again'（{i + 1}s）")
                        _save_screenshot(page, f"try_again_a{attempt}")
                        _status = "try_again"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if is_passed(page):
                        logger.info(f"[Captcha] ✅ 验证通过！（耗时 {i + 1}s）")
                        _status = "passed"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if i % 5 == 0:
                        logger.info(f"  [WAIT] 第 {i + 1}s...")
                _save_screenshot(page, f"timeout_a{attempt}")
                logger.warning(f"[Captcha] 模式 A 超时，准备模式 B（主按钮长按兜底）...")
                continue

            # =================================================================
            # 分支 2（attempt==2）：主按钮 a11y 充能 + 长按兜底
            # =================================================================
            if attempt == 2:
                logger.info("[Captcha] 模式 B：主按钮 a11y 充能 + 长按兜底")

                # 先 a11y 主按钮激活（focus + Space/Enter 连续充能）
                btn_selectors2 = [
                    '[aria-label*="Press"]',
                    '[aria-label*="Human"]',
                    '[aria-label*="Challenge"]',
                    '[role="button"]',
                ]
                main_btn2 = None
                best_area2 = 0
                for sel in btn_selectors2:
                    for cand in (frame.query_selector_all(sel) or []):
                        try:
                            if cand.is_visible():
                                bx = cand.bounding_box()
                                if bx:
                                    area = bx["width"] * bx["height"]
                                    if area > best_area2:
                                        best_area2 = area
                                        main_btn2 = cand
                        except Exception:
                            pass
                if not main_btn2:
                    logger.info("[Captcha] 模式B无主按钮可见，验证可能已通过")
                    if is_passed(page):
                        _status = "passed"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    _status = "no_button"
                    _elapsed_ms = int((_tt.time() - _t0) * 1000)
                    logger.info(
                        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                        f"| page_url={_url} | fingerprint_hash=None"
                    )
                    return _status

                # 2.1) 主按钮先 a11y 充能（focus+Space/Enter 3-5 次）
                _a11y_charge_taps(page, main_btn2)
                if is_passed(page):
                    _status = "passed"
                    _elapsed_ms = int((_tt.time() - _t0) * 1000)
                    logger.info(
                        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                        f"| page_url={_url} | fingerprint_hash=None"
                    )
                    return _status
                if wait_for_press_again(frame, timeout=5):
                    # 已进入 press again，继续后续等待通过
                    pass

                # 2.2) 主按钮长按充能兜底：按住轮询 18-24s
                ok = _main_button_long_hold_until_press_again(page, frame)
                if is_passed(page):
                    logger.info("[Captcha] ✅ 主按钮长按充能后验证通过")
                    _status = "passed"
                    _elapsed_ms = int((_tt.time() - _t0) * 1000)
                    logger.info(
                        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                        f"| page_url={_url} | fingerprint_hash=None"
                    )
                    return _status
                if ok:
                    # 命中 press again，按成功案例再 20-25s 等待后再次激活主按钮
                    after_wait2 = random.uniform(*AFTER_PRESS_AGAIN_WAIT)
                    logger.info(f"[Captcha] 长按充能后进入 Press again，再等 {after_wait2:.1f}s 激活主按钮...")
                    _random_mouse_wait(page, after_wait2)
                    # 再次找主按钮（可能换了 DOM）
                    final_btn = None
                    final_best = 0
                    for sel in btn_selectors2:
                        for cand in (frame.query_selector_all(sel) or []):
                            try:
                                if cand.is_visible():
                                    bx = cand.bounding_box()
                                    if bx and bx["width"] * bx["height"] > final_best:
                                        final_best = bx["width"] * bx["height"]
                                        final_btn = cand
                            except Exception:
                                pass
                    if final_btn:
                        _a11y_charge_taps(page, final_btn)
                    # 最后等待验证结果
                    for i in range(25):
                        time.sleep(1)
                        if has_try_again_error(page):
                            logger.warning(f"[Captcha] ⚠️ 模式B结尾 try again（{i + 1}s）")
                            _status = "try_again"
                            _elapsed_ms = int((_tt.time() - _t0) * 1000)
                            logger.info(
                                f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                                f"| page_url={_url} | fingerprint_hash=None"
                            )
                            return _status
                        if is_passed(page):
                            logger.info(f"[Captcha] ✅ 模式B通过！（耗时 {i + 1}s）")
                            _status = "passed"
                            _elapsed_ms = int((_tt.time() - _t0) * 1000)
                            logger.info(
                                f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                                f"| page_url={_url} | fingerprint_hash=None"
                            )
                            return _status
                else:
                    _save_screenshot(page, f"modeB_longhold_timeout_a{attempt}")
                    logger.warning("[Captcha] 模式B长按充能超时未进入 Press again")
                continue

            # =================================================================
            # 分支 3（attempt==3）：纯鼠标长按 + 更慢节奏
            #   - 跳过主按钮的 a11y 键盘充能（纯鼠标路径）
            #   - 直接走长按充能 22-30s + 密集微抖动 35ms
            #   - Press again 检测 2.2s 频率
            #   - Press again 命中后 22-27s 等待 + 最后鼠标主按钮 click（非 a11y）
            # =================================================================
            logger.info("[Captcha] 模式 C：主按钮纯鼠标长按兜底（慢充能 22-30s + 密集微抖动）")

            btn_selectors3 = [
                '[aria-label*="Press"]',
                '[aria-label*="Human"]',
                '[aria-label*="Challenge"]',
                '[role="button"]',
            ]
            main_btn3 = None
            best_area3 = 0
            for sel in btn_selectors3:
                for cand in (frame.query_selector_all(sel) or []):
                    try:
                        if cand.is_visible():
                            bx = cand.bounding_box()
                            if bx:
                                area = bx["width"] * bx["height"]
                                if area > best_area3:
                                    best_area3 = area
                                    main_btn3 = cand
                    except Exception:
                        pass
            if not main_btn3:
                logger.info("[Captcha] 模式C无主按钮可见，验证可能已通过")
                if is_passed(page):
                    _status = "passed"
                    _elapsed_ms = int((_tt.time() - _t0) * 1000)
                    logger.info(
                        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                        f"| page_url={_url} | fingerprint_hash=None"
                    )
                    return _status
                _status = "no_button"
                _elapsed_ms = int((_tt.time() - _t0) * 1000)
                logger.info(
                    f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                    f"| page_url={_url} | fingerprint_hash=None"
                )
                return _status

            # 纯鼠标路径：跳过 a11y 充能，直接长按 22-30s + 密集微抖动 35ms
            max_s3 = random.uniform(*MAIN_HOLD_MAX_SECONDS_ATTEMPT3)
            ok3 = _main_button_long_hold_until_press_again(
                page,
                frame,
                max_seconds=max_s3,
                poll_interval=MAIN_HOLD_POLL_INTERVAL,
                press_again_every=PRESS_AGAIN_POLL_INTERVAL_ATTEMPT3,
                jitter_interval=MAIN_HOLD_JITTER_INTERVAL_ATTEMPT3,
            )
            if is_passed(page):
                logger.info("[Captcha] ✅ 模式C纯鼠标长按充能后验证通过")
                _status = "passed"
                _elapsed_ms = int((_tt.time() - _t0) * 1000)
                logger.info(
                    f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                    f"| page_url={_url} | fingerprint_hash=None"
                )
                return _status
            if ok3:
                # 命中 press again：22-27s 等待（更长）后最后鼠标主按钮 click 一下（非 a11y）
                after_wait3 = random.uniform(*AFTER_PRESS_AGAIN_WAIT_ATTEMPT3)
                logger.info(f"[Captcha] 模式C长按充能后进入 Press again，再等 {after_wait3:.1f}s 后鼠标单机主按钮...")
                _random_mouse_wait(page, after_wait3)
                # 再次找主按钮（可能换了 DOM）
                final_btn3 = None
                final_best3 = 0
                for sel in btn_selectors3:
                    for cand in (frame.query_selector_all(sel) or []):
                        try:
                            if cand.is_visible():
                                bx = cand.bounding_box()
                                if bx and bx["width"] * bx["height"] > final_best3:
                                    final_best3 = bx["width"] * bx["height"]
                                    final_btn3 = cand
                        except Exception:
                            pass
                if final_btn3:
                    # 纯鼠标单机（非 a11y）：用 _quick_click_element 走 CDP mouse down/up
                    _quick_click_element(page, final_btn3, random.uniform(*HOLD_DURATION), delay_before=random.uniform(0.3, 0.6))
                # 整体等待 25s 验证结果不变
                logger.info("[Captcha] 模式C等待验证结果...")
                for i in range(25):
                    time.sleep(1)
                    if has_try_again_error(page):
                        logger.warning(f"[Captcha] ⚠️ 模式C结尾 try again（{i + 1}s）")
                        _status = "try_again"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if is_passed(page):
                        logger.info(f"[Captcha] ✅ 模式C通过！（耗时 {i + 1}s）")
                        _status = "passed"
                        _elapsed_ms = int((_tt.time() - _t0) * 1000)
                        logger.info(
                            f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                            f"| page_url={_url} | fingerprint_hash=None"
                        )
                        return _status
                    if i % 5 == 0:
                        logger.info(f"  [WAIT C] 第 {i + 1}s...")
            else:
                _save_screenshot(page, f"modeC_longhold_timeout_a{attempt}")
                logger.warning("[Captcha] 模式C长按充能超时未进入 Press again")

        except Exception as e:
            logger.error(f"[Captcha] 异常（尝试 {attempt}）: {e}", exc_info=True)
            _save_screenshot(page, f"exception_a{attempt}")
            _status = "exception"
            _elapsed_ms = int((_tt.time() - _t0) * 1000)
            logger.info(
                f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={attempt} "
                f"| page_url={_url} | fingerprint_hash=None"
            )
            return _status

    _status = "timeout"
    _elapsed_ms = int((_tt.time() - _t0) * 1000)
    logger.info(
        f"[Captcha] [END] 验证结束 | status={_status} | elapsed={_elapsed_ms}ms | attempts={MAX_SOLVE_ATTEMPTS} "
        f"| page_url={_url} | fingerprint_hash=None"
    )
    return _status



def _random_mouse_wait(page: Page, seconds: float):
    """
    分段等待 + 随机鼠标移动 + 页面滚动（模拟人类无意识行为）。

    改进：
    1. 使用贝塞尔曲线移动（非瞬间移动）
    2. 偶尔滚动页面
    3. 高斯分布延迟
    """
    elapsed = 0.0
    while elapsed < seconds:
        chunk = min(random.gauss(1.5, 0.5), seconds - elapsed)
        chunk = max(0.3, chunk)
        time.sleep(chunk)
        elapsed += chunk
        if page:
            try:
                # 60% 概率移动鼠标（贝塞尔曲线）
                if random.random() < 0.6:
                    start_x = random.uniform(200, 1200)
                    start_y = random.uniform(150, 600)
                    end_x = random.uniform(200, 1200)
                    end_y = random.uniform(150, 600)
                    _bezier_move(page, start_x, start_y, end_x, end_y)
                # 20% 概率滚动页面
                if random.random() < 0.2:
                    delta = random.randint(-200, 200)
                    page.mouse.wheel(0, delta)
            except Exception:
                pass


# ============================================================================
# handle_captcha 入口（与旧接口兼容）
# ============================================================================
def handle_captcha(page: Page) -> str:
    """检测并处理 Walmart 人机验证。入口函数。"""
    global _captcha_fail_count
    if not is_captcha_page(page):
        logger.info("[Captcha] 非验证码页面，跳过")
        _bump_stats("skipped")
        logger.info(
            f"[Captcha] [STATS] 累计: total={_captcha_stats['total']} passed={_captcha_stats['passed']} "
            f"passed_detected={_captcha_stats['passed_detected']} skipped={_captcha_stats['skipped']} "
            f"timeout={_captcha_stats['timeout']} exception={_captcha_stats['exception']} "
            f"| 本轮 result=skipped"
        )
        return "skipped"
    logger.warning("[Captcha] 检测到人机验证页面，开始挑战...")
    result = solve_hold_captcha(page, max_attempts=MAX_SOLVE_ATTEMPTS)
    _bump_stats(result)
    logger.info(
        f"[Captcha] [STATS] 累计: total={_captcha_stats['total']} passed={_captcha_stats['passed']} "
        f"passed_detected={_captcha_stats['passed_detected']} skipped={_captcha_stats['skipped']} "
        f"timeout={_captcha_stats['timeout']} exception={_captcha_stats['exception']} "
        f"| 本轮 result={result}"
    )
    if result not in ("passed", "skipped"):
        _captcha_fail_count += 1
        if _captcha_fail_count >= _CAPTCHA_FAIL_WARN_THRESHOLD:
            logger.warning(
                f"[Captcha] ⚠️ 连续失败 {_captcha_fail_count} 次！建议外层调用切 IP + 重启浏览器"
            )
            _captcha_fail_count = 0
    else:
        _captcha_fail_count = 0
    return result


# ============================================================================
# 独立测试入口
# ============================================================================
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("seller_id", type=str, nargs="?", default=None)
    args = parser.parse_args()

    seller_ids = read_seller_ids()
    target = args.seller_id or seller_ids[0]

    logger.info(f"测试店铺: {target}")
    visitor = type("V", (), {
        "seller_id": target,
        "url": WALMART_SHOP_URL.format(seller_id=target),
        "proxy": None,
    })()

    bs = BrowserInstance.get()

    # 启用代理（如果配置启用）
    proxy_server = None
    if PROXY_ENABLED:
        try:
            proxy_info = get_proxy_pool().get()
            if proxy_info is not None:
                proxy_server = proxy_info.to_playwright().get("server")
                if hasattr(proxy_info, "remote_ip"):
                    logger.info(f"[Test] 使用 SS 代理: {proxy_info.remote_ip}:{proxy_info.remote_port}")
                else:
                    logger.info(f"[Test] 使用代理: {proxy_info.raw}")
            else:
                logger.warning("[Test] 代理池返回 None，使用直连")
        except Exception as e:
            logger.warning(f"[Test] 获取代理失败，使用直连: {e}")

    # 确保以指定代理启动 Chrome
    bs.ensure_proxy(proxy_server)
    ctx = bs.manager.get_or_create_context(proxy=proxy_server)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()

    try:
        page.goto(visitor.url, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(3)
        if is_captcha_page(page):
            logger.info("-> 检测到验证码，开始处理")
            ok = handle_captcha(page)
            logger.info(f"结果: {ok}")
        else:
            logger.info("-> 未检测到验证码，尝试强制触发...")
            # 强制触发 CAPTCHA：连续刷新页面直到出现
            for trigger_attempt in range(5):
                logger.info(f"  [Trigger] 第 {trigger_attempt + 1}/5 次刷新...")
                page.reload(wait_until="domcontentloaded", timeout=60_000)
                time.sleep(random.uniform(5, 10))
                if is_captcha_page(page):
                    logger.info("-> 强制触发成功，开始处理")
                    ok = handle_captcha(page)
                    logger.info(f"结果: {ok}")
                    break
                # 模拟人类浏览行为
                try:
                    page.mouse.wheel(0, random.randint(200, 600))
                    time.sleep(random.uniform(0.5, 1.5))
                    page.mouse.wheel(0, -random.randint(100, 300))
                except Exception:
                    pass
            else:
                logger.info("-> 多次刷新后仍未触发 CAPTCHA")
    finally:
        pass
