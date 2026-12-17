# -*- coding: utf-8 -*-
"""Playwright 采集脚本共享的隐身浏览器与上下文构造工具。"""

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def launch_stealth_browser(playwright_ctx, headless: bool = True, proxy=None):
    """启动带反自动化检测参数的标准 Chromium 实例。"""
    kwargs = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled", "--no-sandbox"],
    }
    if proxy:
        kwargs["proxy"] = proxy
    return playwright_ctx.chromium.launch(**kwargs)


def create_stealth_context(
    browser,
    viewport=None,
    user_agent: str = _DEFAULT_USER_AGENT,
    locale: str = "zh-CN",
):
    """创建已注入 webdriver 隐藏脚本的浏览器上下文。"""
    context = browser.new_context(
        viewport=viewport or {"width": 1400, "height": 900},
        user_agent=user_agent,
        locale=locale,
    )
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return context
