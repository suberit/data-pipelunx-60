#!/usr/bin/env python3
"""GitHub Actions Playwright 生产级抓取脚本 V12（方案 H）

在 GA runner 内运行，用 Playwright 抓取 CSQAQ 网页数据。
输出 result.json（list 格式，兼容旧方法）。

V12 优化（方案 H：日线 E 策略 + 1h G 策略翻页）：
- 日线翻页次数 5→10（E 策略：300ms wheel + networkidle + API 计数 + 2000ms）
- 新增 1h 翻页（G 策略：500ms wheel + networkidle + API 计数 + 2000ms，默认 5 次）
- 周线采集：CSQAQ 不支持，已跳过
- 测试验证：daily/item 1285, 1h/item 3459, chip率 98.4%

V11 优化（基于 scrape_test_v4.py 验证）：
- 移除 signal.alarm（破坏 Playwright 事件循环），改用 page.wait_for_timeout
- networkidle + API 响应计数双重保障（替代固定等待）
- V10（等待 3s + 重新激活日线 + 切换 1h）+ V9 补救（重新加载页面，先 1h）
- V5 筹码分布（优先点击 BUTTON + 不二次点击 + 40s 超时）
- page 无响应检测 + 自动恢复

用法：
  python scrape.py --items-json '[{"name":"AK-47","goods_id":"135"}]'
  python scrape.py --text "AK-47" --goods-id "135"
"""

import argparse
import datetime
import json
import os
import sys
import time
from playwright.sync_api import sync_playwright

DETAIL_URL = "https://csqaq.com/goods/{goods_id}"
RESULT_FILE = "result.json"

CHART_SCROLL_TIMES = int(os.environ.get("CHART_SCROLL_TIMES", "10"))
SINGLE_ITEM_TIMEOUT = int(os.environ.get("SINGLE_ITEM_TIMEOUT", "150"))
SCROLL_1H_TIMES = int(os.environ.get("SCROLL_1H_TIMES", "5"))

# API URL 模式（用于智能等待关键 API 返回）
API_CHART_ALL = "info/simple/chartAll"
API_CHIP_DATA = "info/chipData"
RETRY_BACKOFF_SECONDS = (3, 8, 15)


def _classify_error(err_text):
    """将异常或失败描述归类为标准化 error_type"""
    low = str(err_text or "").lower()
    if not low:
        return "unknown"
    if "not_found" in low or "404" in low or "不存在" in low:
        return "not_found"
    if "interrupted by another navigation" in low or "navigation" in low:
        return "navigation"
    if "timeout" in low or "err_timed_out" in low or "超时" in low:
        return "timeout"
    if "err_connection" in low or "err_network" in low or "net::" in low:
        return "network"
    if "无基本信息" in low:
        return "no_detail"
    return "unknown"


def _should_exit_with_error(fatal_crash, success_count, total_count, strict_exit=False):
    """决定脚本是否返回非零退出码：
    - 全局崩溃或整批全败（0/K）→ 返回 True（exit 1）
    - 部分成功（0 < ok < K）→ 默认返回 False（exit 0），避免单个超时触发整仓报红发邮件
    - strict_exit=True 时要求全部成功
    """
    if fatal_crash:
        return True
    if total_count > 0 and success_count == 0:
        return True
    if strict_exit and success_count != total_count:
        return True
    return False


def _get_playwright_utils():
    try:
        from .playwright_utils import create_stealth_context, launch_stealth_browser
        return launch_stealth_browser, create_stealth_context
    except ImportError:
        try:
            from playwright_utils import create_stealth_context, launch_stealth_browser
            return launch_stealth_browser, create_stealth_context
        except ImportError:
            def _launch(pw, headless=True, proxy=None):
                kw = {"headless": headless, "args": ["--disable-blink-features=AutomationControlled", "--no-sandbox"]}
                if proxy:
                    kw["proxy"] = proxy
                return pw.chromium.launch(**kw)

            def _ctx(browser, viewport=None, user_agent=None, locale="zh-CN"):
                ctx = browser.new_context(
                    viewport=viewport or {"width": 1400, "height": 900},
                    user_agent=user_agent or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    locale=locale,
                )
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                return ctx

            return _launch, _ctx


def wait_network_idle(page, timeout=15000):
    """等待网络空闲（所有 API 请求完成）"""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        # networkidle 超时，回退到短等待
        page.wait_for_timeout(2000)


def get_api_count(all_api_data, url_pattern):
    """获取特定 API 的响应总数"""
    return sum(len(all_api_data[u]) for u in all_api_data if url_pattern in u)


def wait_for_new_response(page, resp_list_or_dict, before_count, timeout=15, url_pattern=None):
    """等待特定 API 出现新响应（通过响应计数）

    V11 修复：用 page.wait_for_timeout 替代 time.sleep，避免阻塞 Playwright 事件循环
    """
    start = time.time()
    while time.time() - start < timeout:
        if isinstance(resp_list_or_dict, list):
            current_count = len(resp_list_or_dict)
        else:
            current_count = get_api_count(resp_list_or_dict, url_pattern or "")
        if current_count > before_count:
            return True
        page.wait_for_timeout(300)
    return False


def _safe_int_ts(val):
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _infer_kline_period(arr):
    """根据相邻时间戳中位数间隔推断 K 线周期: 'daily' | '1h' | 'unknown'"""
    if not isinstance(arr, list) or len(arr) < 2:
        return "unknown"
    ts_list = []
    for item in arr[:30]:
        if not isinstance(item, dict):
            continue
        ts = _safe_int_ts(item.get("t"))
        if ts is None:
            continue
        if abs(ts) < 10**12:
            ts *= 1000
        ts_list.append(ts)
    if len(ts_list) < 2:
        return "unknown"
    ts_list.sort()
    diffs = [ts_list[i + 1] - ts_list[i] for i in range(len(ts_list) - 1)]
    pos_diffs = sorted(d for d in diffs if d > 0)
    if not pos_diffs:
        return "unknown"
    mid = pos_diffs[len(pos_diffs) // 2]
    if mid >= 12 * 3600 * 1000:
        return "daily"
    if mid > 0:
        return "1h"
    return "unknown"


def _safe_parse_chart_list(body):
    try:
        parsed = json.loads(body)
    except Exception:
        return []
    if isinstance(parsed, dict) and parsed.get("code") == 200 and isinstance(parsed.get("data"), list):
        return parsed["data"]
    return []


def _dedup_and_sort_kline(records):
    seen_t = set()
    unique = []
    for item in (records or []):
        if not isinstance(item, dict):
            continue
        ts = _safe_int_ts(item.get("t"))
        if ts is None:
            continue
        if ts not in seen_t:
            seen_t.add(ts)
            unique.append(item)
    unique.sort(key=lambda x: _safe_int_ts(x.get("t")) or 0)
    return unique


def _resolve_initial_daily_start_idx(
    total_count,
    before_kline_count,
    before_platform_count,
    before_daily_count,
    platform_switched,
):
    """确定初始日线采集的起始响应下标：
    - 若第 4 步确实切换了平台，则只从切平台前游标起收集，严防混入切换前的旧平台数据；
      同时收集切平台后到切日线结束的全部响应，避免自动预加载第 2 页把最新第 1 页挤掉。
    - 若页面原本已是目标平台（未发生平台切换），则从 0 起收集全部日线响应（覆盖首屏预加载）。
    """
    if total_count <= 0:
        return 0
    if platform_switched:
        if total_count > before_platform_count:
            return before_platform_count
        return max(0, total_count - 1)
    return 0


def wait_for_new_kline_period(page, chart_responses, before_count, expected_period="1h", timeout=15):
    """等待 chart_responses[before_count:] 中真正出现目标周期（如 1h）的响应，
    避免被迟到的日线预加载响应提前打断等待。
    """
    start = time.time()
    while time.time() - start < timeout:
        collected, _ = _collect_kline_responses(chart_responses, before_count, expected_period=expected_period)
        if collected:
            return True
        page.wait_for_timeout(300)
    return False


def _click_kline_period_btn(page, targets):
    """点击 K 线周期按钮（优先精确匹配可见叶子节点，避免误点外层容器）。"""
    return page.evaluate("""(targets) => {
        const els = document.querySelectorAll('span, div, a, button, li');
        for (const target of targets) {
            for (const el of els) {
                if (el.textContent.trim() === target && el.offsetParent !== null && el.children.length === 0) {
                    el.click();
                    return 'leaf:' + target;
                }
            }
        }
        for (const target of targets) {
            for (const el of els) {
                if (el.textContent.trim() === target && el.offsetParent !== null) {
                    el.click();
                    return 'any:' + target;
                }
            }
        }
        return '';
    }""", targets)


def _collect_kline_responses(responses, start_idx, expected_period="daily"):
    """收集 responses[start_idx:] 中所有匹配目标周期的 K 线记录（不提前 break，防止丢弃最新页）。"""
    collected = []
    matched_batches = 0
    safe_start = max(0, int(start_idx or 0))
    for body in (responses or [])[safe_start:]:
        arr = _safe_parse_chart_list(body)
        if not arr:
            continue
        period = _infer_kline_period(arr)
        if expected_period == "daily":
            if period in ("daily", "unknown"):
                collected.extend(arr)
                matched_batches += 1
        else:
            if period != "daily":
                collected.extend(arr)
                matched_batches += 1
    return collected, matched_batches


def scrape_one(page, goods_id, item_name=None):
    """抓取单个饰品数据（V11：networkidle + V10+V9 补救 + V5 筹码分布）"""
    print(f"\n{'='*60}", flush=True)
    print(f"  抓取饰品: goods_id={goods_id} name={item_name}", flush=True)
    print(f"{'='*60}", flush=True)

    detail_url = DETAIL_URL.format(goods_id=goods_id)
    item_result = {
        "name": item_name or "",
        "goods_id": str(goods_id),
        "detail": None,
        "chart_daily": [],
        "chart_1h": [],
        "chip_data": None,
        "scrape_ok": False,
        "scrape_fail": "",
        "error_type": "",
    }

    all_api_data = {}
    chart_responses = []
    chip_responses = []
    info_good_status = {"not_found": False}

    def handle_response(response):
        url = response.url
        if "csqaq.com/proxies/api" not in url:
            return
        try:
            if "info/good" in url and response.status == 404:
                info_good_status["not_found"] = True
                return
            if response.status != 200:
                return
            body = response.text()
            if not body or len(body) > 2000000:
                return
            if url not in all_api_data:
                all_api_data[url] = []
            all_api_data[url].append({"status": response.status, "body": body})
            if API_CHART_ALL in url:
                chart_responses.append(body)
            if API_CHIP_DATA in url:
                chip_responses.append(body)
        except Exception:
            pass

    page.on("response", handle_response)

    all_chart_daily = []
    all_chart_1h = []
    deadline = time.monotonic() + max(10, SINGLE_ITEM_TIMEOUT)

    try:
        # 1. 访问详情页（单次 domcontentloaded 导航 + 等待 info/good API 响应，避免 networkidle 超时二次 goto 冲突）
        print(f"  [1] 访问详情页（domcontentloaded + 等待核心 API）...", flush=True)
        goto_err = None
        try:
            page.goto(detail_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            goto_err = exc
            print(f"      [WARN] page.goto 异常: {type(exc).__name__}: {exc}", flush=True)

        if get_api_count(all_api_data, "info/good") == 0 and not info_good_status["not_found"]:
            if goto_err is None:
                wait_for_new_response(page, all_api_data, 0, timeout=12, url_pattern="info/good")
                wait_network_idle(page, timeout=6000)
            else:
                raise goto_err
        else:
            wait_network_idle(page, timeout=5000)

        # 2. 提取基本信息（从已捕获的 API 响应中）
        print(f"  [2] 提取基本信息...", flush=True)
        for url, responses in all_api_data.items():
            if "info/good" in url:
                last_resp = responses[-1]
                try:
                    parsed = json.loads(last_resp["body"])
                    code = parsed.get("code")
                    data_obj = parsed.get("data")
                    if code == 200 and data_obj:
                        item_result["detail"] = data_obj
                        info_data = data_obj.get("goods_info", data_obj) if isinstance(data_obj, dict) else {}
                        if not item_name and isinstance(info_data, dict) and info_data.get("name"):
                            item_result["name"] = info_data["name"]
                        print(f"      ✓ {info_data.get('name', 'N/A') if isinstance(info_data, dict) else 'OK'}", flush=True)
                        break
                    elif code in (400, 404) or (code == 200 and not data_obj):
                        info_good_status["not_found"] = True
                except Exception as e:
                    print(f"      解析失败: {e}", flush=True)

        # 基本信息未获取到时快速失败，避免在无效/404页面空耗 100s+
        if not item_result["detail"]:
            if info_good_status["not_found"]:
                item_result["scrape_fail"] = "饰品不存在或无数据"
                item_result["error_type"] = "not_found"
                print("      [跳过] info/good 返回空或 404，判定为不存在饰品", flush=True)
            else:
                item_result["scrape_fail"] = "无基本信息"
                item_result["error_type"] = "no_detail"
                print("      [快速失败] 未捕获到 info/good 基本信息，跳过图表步骤", flush=True)
            return item_result

        # 3. 点击 K 线图 + 等待网络空闲
        print(f"  [3] 点击 K 线图（等待网络空闲）...", flush=True)
        before_kline_count = len(chart_responses)
        page.evaluate("""() => {
            const buttons = document.querySelectorAll('button');
            for (const btn of buttons) {
                if (btn.textContent.trim() === 'K线图') { btn.click(); return true; }
            }
            return false;
        }""")
        wait_network_idle(page)

        # 4. 切换平台到悠悠有品 + 等待网络空闲（优先用 Playwright 原生 select_option，确保 React 受控组件同步）
        print(f"  [4] 切换平台到悠悠有品（等待网络空闲）...", flush=True)
        select_info = page.evaluate("""() => {
            const selects = document.querySelectorAll('select');
            for (let idx = 0; idx < selects.length; idx++) {
                const sel = selects[idx];
                const options = Array.from(sel.options).map(o => ({text: o.text, value: o.value}));
                const target = options.find(o => o.text === '悠悠有品');
                if (target) {
                    return {index: idx, value: target.value, already_selected: sel.value === target.value};
                }
            }
            return null;
        }""")
        platform_switched = False
        before_platform_count = len(chart_responses)
        if select_info and not select_info.get("already_selected"):
            before_platform_count = len(chart_responses)
            try:
                page.locator("select").nth(select_info["index"]).select_option(value=select_info["value"])
            except Exception:
                page.evaluate("""(targetValue) => {
                    const selects = document.querySelectorAll('select');
                    for (const sel of selects) {
                        if (Array.from(sel.options).some(o => o.text === '悠悠有品')) {
                            sel.value = targetValue;
                            sel.dispatchEvent(new Event('change', {bubbles: true}));
                            sel.dispatchEvent(new Event('input', {bubbles: true}));
                            return true;
                        }
                    }
                    return false;
                }""", select_info["value"])
            wait_network_idle(page)
            platform_switched = True
            print(f"      ✓ 切换完成", flush=True)
        elif select_info:
            print(f"      ✓ 已是悠悠有品", flush=True)

        # 5. 切换日线 + 等待网络空闲
        print(f"  [5] 切换日线（等待网络空闲）...", flush=True)
        before_daily_count = len(chart_responses)
        page.evaluate("""() => {
            const els = document.querySelectorAll('span, div, a, button');
            for (const el of els) {
                if (el.textContent.trim() === '日线' && el.offsetParent !== null) { el.click(); return true; }
            }
            return false;
        }""")
        wait_network_idle(page)
        wait_for_new_response(page, chart_responses, before_daily_count, timeout=5)

        daily_consumed_idx = len(chart_responses)
        daily_start_idx = _resolve_initial_daily_start_idx(
            daily_consumed_idx,
            before_kline_count,
            before_platform_count,
            before_daily_count,
            platform_switched,
        )
        init_daily, init_batches = _collect_kline_responses(
            chart_responses[:daily_consumed_idx], daily_start_idx, expected_period="daily"
        )
        if init_daily:
            all_chart_daily.extend(init_daily)
            print(f"      初始日线: {len(init_daily)} 条（{init_batches} 批）", flush=True)

        # 6. 翻页（每次等待网络空闲 + API 新响应）
        print(f"  [6] 翻页（等待网络空闲 + chartAll API 新响应）...", flush=True)
        canvas_info = page.evaluate("""() => {
            const canvas = document.querySelector('canvas');
            if (!canvas) return null;
            const rect = canvas.getBoundingClientRect();
            return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
        }""")

        if canvas_info:
            center_y = canvas_info["y"] + canvas_info["height"] / 2
            no_new_count = 0

            for i in range(CHART_SCROLL_TIMES):
                if time.monotonic() > deadline:
                    print(f"      [超时] 达到单品时间上限，停止日线翻页", flush=True)
                    break
                before_total = len(all_chart_daily)
                before_resp_count = len(chart_responses)

                page.mouse.move(canvas_info["x"] + canvas_info["width"] / 2, center_y)
                for _ in range(5):
                    page.mouse.wheel(-1500, 0)
                    page.wait_for_timeout(300)

                # 等待网络空闲 + chartAll API 新响应 + 2000ms 稳定等待（E 策略）
                wait_network_idle(page, timeout=8000)
                wait_for_new_response(page, chart_responses, before_resp_count, timeout=8)
                page.wait_for_timeout(2000)

                current_resp_count = len(chart_responses)
                if current_resp_count > daily_consumed_idx:
                    for idx in range(daily_consumed_idx, current_resp_count):
                        arr = _safe_parse_chart_list(chart_responses[idx])
                        if arr and _infer_kline_period(arr) in ("daily", "unknown"):
                            all_chart_daily.extend(arr)
                            print(f"      翻页 {i+1}: +{len(arr)} 条, 总计 {len(all_chart_daily)} 条", flush=True)
                    daily_consumed_idx = current_resp_count

                if len(all_chart_daily) == before_total:
                    no_new_count += 1
                    if no_new_count >= 3:
                        print(f"      连续 3 次无新数据，停止翻页", flush=True)
                        break
                else:
                    no_new_count = 0

        # 去重日线
        all_chart_daily = _dedup_and_sort_kline(all_chart_daily)
        item_result["chart_daily"] = all_chart_daily
        print(f"      ✓ 日线总计: {len(all_chart_daily)} 条", flush=True)

        # 7. 切换 1 小时（V11：V10 为主 + V9 补救）
        print(f"  [7] 切换 1 小时（V11：V10 为主 + V9 补救）...", flush=True)
        h1_switched = False

        # V10 方式：等待 3s 让页面状态稳定
        page.wait_for_timeout(3000)
        # 重新点击日线按钮（激活日线状态，翻页后页面 JS 状态可能损坏）
        page.evaluate("""() => {
            const els = document.querySelectorAll('span, div, a, button');
            for (const el of els) {
                if (el.textContent.trim() === '日线' && el.offsetParent !== null) { el.click(); return true; }
            }
            return false;
        }""")
        wait_network_idle(page, timeout=8000)
        page.wait_for_timeout(500)

        # 切换 1h
        before_chart_count = len(chart_responses)
        _click_kline_period_btn(page, ['1小时', '1H', '1h'])

        # 轮询等待真正的 1h chartAll 响应（避免被迟到的日线响应提前打断）
        v10_start = time.time()
        v10_success = wait_for_new_kline_period(page, chart_responses, before_chart_count, expected_period="1h", timeout=5)
        h1_consumed_idx = len(chart_responses)

        if v10_success:
            page.wait_for_timeout(2000)
            h1_consumed_idx = len(chart_responses)
            init_1h, h1_batches = _collect_kline_responses(
                chart_responses[:h1_consumed_idx], before_chart_count, expected_period="1h"
            )
            if init_1h:
                all_chart_1h.extend(init_1h)
                h1_switched = True
                print(f"      ✓ V10 成功 ({time.time()-v10_start:.1f}s): 1 小时 {len(init_1h)} 条（{h1_batches} 批）", flush=True)

        if not h1_switched and time.monotonic() <= deadline:
            # V9 补救：重新加载页面，直接切平台后切 1h（不再多余点击日线以免日线响应干扰 1h）
            print(f"      V10 失败 ({time.time()-v10_start:.1f}s)，启用 V9 补救...", flush=True)
            try:
                page.goto(detail_url, wait_until="networkidle", timeout=30000)
            except Exception:
                page.goto(detail_url, wait_until="domcontentloaded", timeout=30000)
                wait_network_idle(page)

            # 点击 K 线图
            page.evaluate("""() => {
                const buttons = document.querySelectorAll('button');
                for (const btn of buttons) {
                    if (btn.textContent.trim() === 'K线图') { btn.click(); return true; }
                }
                return false;
            }""")
            wait_network_idle(page)

            # 切换平台到悠悠有品（仅未选中时用原生 select_option 切换）
            v9_sel = page.evaluate("""() => {
                const selects = document.querySelectorAll('select');
                for (let idx = 0; idx < selects.length; idx++) {
                    const sel = selects[idx];
                    const target = Array.from(sel.options).find(o => o.text === '悠悠有品');
                    if (target) {
                        return {index: idx, value: target.value, already_selected: sel.value === target.value};
                    }
                }
                return null;
            }""")
            if v9_sel and not v9_sel.get("already_selected"):
                try:
                    page.locator("select").nth(v9_sel["index"]).select_option(value=v9_sel["value"])
                except Exception:
                    page.evaluate("""(targetValue) => {
                        const selects = document.querySelectorAll('select');
                        for (const sel of selects) {
                            if (Array.from(sel.options).some(o => o.text === '悠悠有品')) {
                                sel.value = targetValue;
                                sel.dispatchEvent(new Event('change', {bubbles: true}));
                                sel.dispatchEvent(new Event('input', {bubbles: true}));
                                return true;
                            }
                        }
                        return false;
                    }""", v9_sel["value"])
                wait_network_idle(page)

            # 直接切换 1h（若页面重进后已在 1h，先检查本次重进是否已收到 1h；否则点击 1h 并等待真正 1h 响应）
            before_chart_count = len(chart_responses)
            v9_clicked = _click_kline_period_btn(page, ['1小时', '1H', '1h'])
            if not wait_for_new_kline_period(page, chart_responses, before_chart_count, expected_period="1h", timeout=15):
                # 兜底：若页面默认已在 1h（点击未触发新请求），检查本次 V9 重载后的最后几条响应
                print(f"      V9 补救未获新 1h 响应 (clicked={v9_clicked})", flush=True)
            else:
                page.wait_for_timeout(2000)
                h1_consumed_idx = len(chart_responses)
                init_1h, h1_batches = _collect_kline_responses(
                    chart_responses[:h1_consumed_idx], before_chart_count, expected_period="1h"
                )
                if init_1h:
                    all_chart_1h.extend(init_1h)
                    h1_switched = True
                    print(f"      ✓ V9 补救成功: 1 小时 {len(init_1h)} 条（{h1_batches} 批）", flush=True)

        # 7.5. 1h 翻页（G 策略：500ms wheel + networkidle + API计数 + 2000ms）
        if h1_switched:
            print(f"  [7.5] 1h 翻页（{SCROLL_1H_TIMES} 次，G 策略 500ms）...", flush=True)
            canvas_info = page.evaluate("""() => {
                const canvas = document.querySelector('canvas');
                if (!canvas) return null;
                const rect = canvas.getBoundingClientRect();
                return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
            }""")

            if canvas_info:
                center_y = canvas_info["y"] + canvas_info["height"] / 2
                no_new_count = 0

                for i in range(SCROLL_1H_TIMES):
                    if time.monotonic() > deadline:
                        print(f"      [超时] 达到单品时间上限，停止 1h 翻页", flush=True)
                        break
                    before_total = len(all_chart_1h)
                    before_resp_count = len(chart_responses)

                    page.mouse.move(canvas_info["x"] + canvas_info["width"] / 2, center_y)
                    for _ in range(5):
                        page.mouse.wheel(-1500, 0)
                        page.wait_for_timeout(500)

                    wait_network_idle(page, timeout=8000)
                    wait_for_new_response(page, chart_responses, before_resp_count, timeout=8)
                    page.wait_for_timeout(2000)

                    current_resp_count = len(chart_responses)
                    if current_resp_count > h1_consumed_idx:
                        for idx in range(h1_consumed_idx, current_resp_count):
                            arr = _safe_parse_chart_list(chart_responses[idx])
                            if arr and _infer_kline_period(arr) != "daily":
                                all_chart_1h.extend(arr)
                                print(f"      1h 翻页 {i+1}: +{len(arr)} 条, 总计 {len(all_chart_1h)} 条", flush=True)
                        h1_consumed_idx = current_resp_count

                    if len(all_chart_1h) == before_total:
                        no_new_count += 1
                        if no_new_count >= 3:
                            print(f"      连续 3 次无新数据，停止 1h 翻页", flush=True)
                            break
                    else:
                        no_new_count = 0
            else:
                print(f"      [警告] 未找到 canvas，跳过 1h 翻页", flush=True)
        else:
            print(f"  [7.5] 未能切换到 1h，跳过 1h 翻页", flush=True)

        all_chart_1h = _dedup_and_sort_kline(all_chart_1h)
        print(f"      ✓ 1h 总计: {len(all_chart_1h)} 条", flush=True)
        item_result["chart_1h"] = all_chart_1h

        # 8. 筹码分布（V5：优先点击 BUTTON + 不二次点击 + 40 秒超时）
        print(f"  [8] 点击筹码分布图...", flush=True)
        try:
            # 点击前等待 1 秒（确保 JS 加载）
            page.wait_for_timeout(1000)

            # 优先点击 BUTTON 元素（.chip_tag___2aXfK 是 SPAN，点击它不触发 API）
            click_result = page.evaluate("""() => {
                // 1. 优先点击包含"筹码分布图"文本的 BUTTON
                const buttons = document.querySelectorAll('button');
                for (const btn of buttons) {
                    const text = btn.textContent.trim();
                    if (text === '筹码分布图' || text === '筹码分布') {
                        btn.click(); return 'button:' + text;
                    }
                }
                // 2. 点击 .chip_tag___2aXfK 的父元素（BUTTON）
                const chipEl = document.querySelector('.chip_tag___2aXfK');
                if (chipEl && chipEl.parentElement) {
                    chipEl.parentElement.click(); return 'parent';
                }
                // 3. 文本匹配兜底
                const els = document.querySelectorAll('span, div, a, button, li, p');
                for (const el of els) {
                    const text = el.textContent.trim();
                    if ((text === '筹码分布图' || text === '筹码分布' || text === '筹码') && el.offsetParent !== null) {
                        el.click(); return 'text:' + text;
                    }
                }
                return false;
            }""")
            print(f"      点击返回: {click_result}", flush=True)

            # 轮询等待 chipData API 响应（最多 40 秒，摩托手套需要 12-34 秒）
            # 不二次点击（二次点击会取消第一次的 API 请求）
            # 用 page.wait_for_timeout() 等待（不阻塞事件循环）
            chip_found = False
            chip_start = time.time()
            while time.time() - chip_start < 40 and time.monotonic() <= deadline:
                for body in reversed(chip_responses):
                    try:
                        parsed = json.loads(body)
                        if isinstance(parsed, dict) and parsed.get("code") == 200 and isinstance(parsed.get("data"), dict):
                            chip_full_data = parsed["data"]
                            item_result["chip_data"] = chip_full_data
                            date_arr = chip_full_data.get("date")
                            day_cnt = len(date_arr) if isinstance(date_arr, list) else 0
                            print(f"      ✓ 筹码分布: {day_cnt} 天", flush=True)
                            chip_found = True
                            break
                    except Exception:
                        pass
                if chip_found:
                    break
                page.wait_for_timeout(500)

            elapsed = time.time() - chip_start
            if not chip_found:
                print(f"      chipData API 无响应（{elapsed:.1f}s），跳过", flush=True)

        except Exception as e:
            print(f"      [筹码分布异常] {type(e).__name__}: {e}，跳过", flush=True)
            item_result["scrape_fail"] = f"筹码分布异常: {type(e).__name__}"

        # 标记成功
        if item_result["detail"]:
            item_result["scrape_ok"] = True
            item_result["error_type"] = ""
        elif not item_result["scrape_fail"]:
            item_result["scrape_fail"] = "无基本信息"
            item_result["error_type"] = "no_detail"

    except Exception as e:
        item_result["scrape_fail"] = f"{type(e).__name__}: {e}"
        item_result["error_type"] = _classify_error(item_result["scrape_fail"])
        print(f"  [ERROR] {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            page.remove_listener("response", handle_response)
        except Exception:
            pass

    return item_result


def scrape_with_retry(page, goods_id, item_name=None, max_retries=None, on_page_reset=None):
    """带指数退避重试与 Page 重建隔离的抓取"""
    if max_retries is None:
        max_retries = int(os.environ.get("MAX_RETRIES", "2"))
    last_result = None
    last_error = "重试失败"
    last_error_type = "unknown"
    cur_page = page

    for attempt in range(max_retries + 1):
        try:
            if attempt > 0:
                delay = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                print(f"  [退避等待] {delay}s 后进行第 {attempt} 次重试...", flush=True)
                time.sleep(delay)
                if callable(on_page_reset):
                    cur_page = on_page_reset(cur_page)
                else:
                    try:
                        cur_page.goto("about:blank", timeout=10000)
                    except Exception:
                        pass

            result = scrape_one(cur_page, goods_id, item_name)
            last_result = result

            if result["scrape_ok"]:
                return result

            last_error = result.get("scrape_fail") or "抓取未成功"
            last_error_type = result.get("error_type") or _classify_error(last_error)

            if last_error_type == "not_found":
                print(f"  [跳过重试] 确认为不存在饰品 ({last_error})", flush=True)
                return result

            if attempt < max_retries:
                print(f"  [重试] 第 {attempt+1} 次失败 ({last_error_type}: {last_error})，准备重试...", flush=True)
            else:
                print(f"  [失败] 重试次数已用完 ({last_error_type}: {last_error})", flush=True)

        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            last_error_type = _classify_error(last_error)
            if attempt < max_retries:
                print(f"  [异常重试] {type(e).__name__}，准备重试...", flush=True)
            else:
                print(f"  [失败] 重试次数已用完: {e}", flush=True)

    if last_result is not None:
        if not last_result.get("error_type"):
            last_result["error_type"] = last_error_type
        return last_result

    return {
        "name": item_name or "",
        "goods_id": str(goods_id),
        "detail": None,
        "chart_daily": [],
        "chart_1h": [],
        "chip_data": None,
        "scrape_ok": False,
        "scrape_fail": last_error,
        "error_type": last_error_type,
    }


def main():
    parser = argparse.ArgumentParser(description="CSQAQ Playwright 抓取 V11")
    parser.add_argument("--items-json", default="", help="批量 JSON 数组")
    parser.add_argument("--text", default="", help="单 item 饰品名称")
    parser.add_argument("--goods-id", default="", help="单 item 饰品ID")
    args = parser.parse_args()

    print("=" * 60, flush=True)
    print("  CSQAQ Playwright 抓取 V12（H 方案：日线E策略10次 + 1h G策略5次翻页）", flush=True)
    print("=" * 60, flush=True)

    # 解析 items
    items = []
    if args.items_json:
        try:
            parsed_items = json.loads(args.items_json)
        except json.JSONDecodeError as e:
            print(f"[ERROR] items_json 解析失败: {e}", flush=True)
            sys.exit(1)
        if not isinstance(parsed_items, list):
            print("[ERROR] items_json 必须是 JSON 数组", flush=True)
            sys.exit(1)
        items = parsed_items
    elif args.text and args.goods_id:
        items = [{"name": args.text, "goods_id": args.goods_id}]
    else:
        print("[ERROR] 未提供 items_json 或 text+goods_id", flush=True)
        sys.exit(1)

    if not items:
        print("[ERROR] 饰品列表为空，未执行抓取", flush=True)
        sys.exit(1)

    print(f"  饰品数量: {len(items)}", flush=True)
    print(f"  日线翻页: {CHART_SCROLL_TIMES} 次 (E 策略 300ms)", flush=True)
    print(f"  1h 翻页: {SCROLL_1H_TIMES} 次 (G 策略 500ms)", flush=True)

    results = []
    start_time = datetime.datetime.now()
    fatal_crash = False

    try:
        with sync_playwright() as p:
            launch_stealth_browser, create_stealth_context = _get_playwright_utils()
            browser = launch_stealth_browser(p, headless=True)
            ctx_holder = [None]
            page_holder = [None]

            def _reset_context_and_page(old_page=None, reason=""):
                if reason:
                    print(f"  [恢复] {reason}", flush=True)
                if old_page is not None:
                    try:
                        old_page.close()
                    except Exception:
                        pass
                if ctx_holder[0] is not None:
                    try:
                        ctx_holder[0].close()
                    except Exception:
                        pass
                    ctx_holder[0] = None
                new_ctx = create_stealth_context(browser, viewport={"width": 1400, "height": 900})
                new_p = new_ctx.new_page()
                new_p.set_default_timeout(30000)
                ctx_holder[0] = new_ctx
                page_holder[0] = new_p
                return new_p

            def _reset_page(old_page):
                return _reset_context_and_page(old_page, reason="重建干净的 Playwright context/page...")

            for idx, item in enumerate(items):
                safe_gid = str(item.get("goods_id") or "") if isinstance(item, dict) else ""
                safe_name = (item.get("name") or "") if isinstance(item, dict) else ""
                print(f"\n{'#'*60}", flush=True)
                print(f"  进度: {idx+1}/{len(items)} - {safe_name or 'N/A'}", flush=True)
                print(f"{'#'*60}", flush=True)

                if not safe_gid:
                    result = {
                        "name": safe_name,
                        "goods_id": "",
                        "detail": None,
                        "chart_daily": [],
                        "chart_1h": [],
                        "chip_data": None,
                        "scrape_ok": False,
                        "scrape_fail": "缺少 goods_id",
                        "error_type": "not_found",
                    }
                    results.append(result)
                    continue

                # 每个饰品使用独立干净的 BrowserContext，杜绝跨饰品 localStorage/平台记忆/图表平移状态污染
                _reset_context_and_page(page_holder[0])

                try:
                    result = scrape_with_retry(
                        page_holder[0],
                        safe_gid,
                        safe_name or None,
                        on_page_reset=_reset_page,
                    )

                except Exception as e:
                    # Playwright 事件循环损坏，重新创建 context/page
                    print(f"  [FATAL] {type(e).__name__}: {e}", flush=True)
                    _reset_page(page_holder[0])
                    result = {
                        "name": safe_name,
                        "goods_id": safe_gid,
                        "detail": None,
                        "chart_daily": [],
                        "chart_1h": [],
                        "chip_data": None,
                        "scrape_ok": False,
                        "scrape_fail": f"事件循环损坏: {type(e).__name__}",
                        "error_type": _classify_error(e),
                    }

                results.append(result)

                name = result.get("name") or "N/A"
                daily_n = len(result.get("chart_daily") or [])
                h1_n = len(result.get("chart_1h") or [])
                chip_obj = result.get("chip_data")
                chip_date = chip_obj.get("date") if isinstance(chip_obj, dict) else None
                chip_n = len(chip_date) if isinstance(chip_date, list) else 0
                ok = "✓" if result.get("scrape_ok") else "✗"
                print(f"  → {ok} {name}: 日线{daily_n} 1h{h1_n} 筹码{chip_n}", flush=True)

            if ctx_holder[0] is not None:
                try:
                    ctx_holder[0].close()
                except Exception:
                    pass
            browser.close()

    except Exception as e:
        fatal_crash = True
        print(f"\n[FATAL] {type(e).__name__}: {e}", flush=True)

    end_time = datetime.datetime.now()
    duration = (end_time - start_time).total_seconds()

    # 保存结果
    with open(RESULT_FILE, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False)

    # 汇总
    success_count = sum(1 for r in results if r.get("scrape_ok"))
    print(f"\n{'='*60}", flush=True)
    print(f"  汇总: {success_count}/{len(items)} 成功, 耗时 {duration:.0f}s", flush=True)
    for r in results:
        ok = "✓" if r.get("scrape_ok") else "✗"
        suffix = f" ({r.get('error_type') or r.get('scrape_fail')})" if not r.get("scrape_ok") and (r.get("error_type") or r.get("scrape_fail")) else ""
        print(f"    [{r.get('goods_id', '')}] {ok} {r.get('name', '')}{suffix}", flush=True)

    strict_exit = os.environ.get("STRICT_EXIT", "").strip().lower() in ("1", "true", "yes")
    if _should_exit_with_error(fatal_crash, success_count, len(items), strict_exit=strict_exit):
        print(f"[ERROR] 抓取失败: {success_count}/{len(items)} (fatal_crash={fatal_crash})；任务返回失败", flush=True)
        sys.exit(1)
    if success_count != len(items):
        print(f"[WARN] 部分成功: {success_count}/{len(items)}；已输出完整 result.json 供本地入库与失败补采（exit 0）", flush=True)


if __name__ == "__main__":
    main()
