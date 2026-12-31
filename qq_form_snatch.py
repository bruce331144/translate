# -*- coding: utf-8 -*-
"""
腾讯文档收集表 · 极速通用抢填模板（Playwright）

速度优化点：
  1. 拦截图片/字体/媒体请求，页面加载更快
  2. 页面内 MutationObserver 监听 DOM，字段一出现立刻响应（毫秒级），不依赖整页轮询
  3. 监听超时兜底自动刷新，可设 0 间隔连续重试
  4. 登录态持久化，免每次扫码

安装：pip install playwright && playwright install chromium
运行：python qq_form_snatch.py
"""

import os
import time
from datetime import datetime

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ============================ 配置区（只需改这里） ============================
CONFIG = {
    # 收集表链接
    "form_url": "https://docs.qq.com/form/page/DRURwa3NzdW1KbGdE?u=078f488c55e24de499ee3c0e11d2adf3&nlc=1#/fill",

    # 文本题/下拉题答案：按「题目标题关键字 -> 答案」配置，逐题精确填写
    "answers_by_title": {"姓名": "钱胤铭", "学号": "20260229", "专业": "能源", "去哪里": "1"},

    # 多选题：把要勾选的选项文字全部列出来（可多个），会与页面选项精确匹配
    # 例如 ["选项A", "选项C", "选项D"]
    "checkbox_choices": ["1", "2", "3", "4"],

    # 开抢时间："2026-11-24 20:00:00"；None = 立即开始
    "start_at": "2026-11-29 15:10:00",

    # 表单正式开放时间，临近该时间自动加密刷新频率
    "open_at": "2026-11-29 15:10:00",

    # 单次页面内监听时长（秒）：到点仍未开放则刷新页面再来一轮
    "watch_timeout": 5.0,

    # 每轮刷新之间的间隔（秒），0 = 不间断刷新（最激进）
    "poll_interval": 0.0,

    # 提交按钮文字
    "submit_text": "Submit",

    # True = 无头模式（更快）；首次调试务必 False，亲眼确认填写正确
    "headless": True,

    # 拦截静态资源提速；若页面显示异常可关掉
    "block_resources": True,

    # 登录态保存目录（首次运行需扫码登录一次）
    "user_data_dir": os.path.join(os.path.dirname(os.path.abspath(__file__)), ".browser_profile"),

    # 总超时时长（秒）
    "max_duration": 900,
}
# ===========================================================================

NOT_OPEN_KEYWORDS = ["未开始", "暂未开始", "尚未开始", "已结束", "已经结束", "已停止", "已满"]

# 页面内监听脚本：DOM 一变就检查，字段出现立即返回 true；超时返回 false
WATCH_JS = """
(args) => new Promise(resolve => {
    const [timeoutMs, keywords, optionTexts] = args;
    const hasFields = () => {
        // 有文本输入框，或页面上出现了任一目标选项文字，即视为表单已开放
        if (document.querySelectorAll("input[type=text], input:not([type]), textarea, [contenteditable=true]").length > 0) return true;
        if (document.querySelectorAll("input[type=checkbox]").length > 0) return true;
        const text = document.body ? document.body.innerText : "";
        return optionTexts.some(t => text.includes(t));
    };
    const notOpen = () => keywords.some(k => document.body && document.body.innerText.includes(k));
    const check = () => hasFields() && !notOpen();

    if (check()) return resolve(true);

    const observer = new MutationObserver(() => {
        if (check()) { observer.disconnect(); resolve(true); }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true, characterData: true });

    setTimeout(() => { observer.disconnect(); resolve(false); }, timeoutMs);
})
"""


def wait_for_start():
    if not CONFIG["start_at"]:
        return
    target = datetime.strptime(CONFIG["start_at"], "%Y-%m-%d %H:%M:%S").timestamp()
    delta = target - time.time()
    if delta > 0:
        print(f"[等待] 距开抢 {delta:.1f} 秒")
        time.sleep(delta)


def ensure_fill_tab(page):
    """创建者账号打开时默认是统计页，需要切到填写页；已有题目则跳过。"""
    if page.locator("div.question").count() > 0:
        return
    for tab in ["Fill", "填写"]:
        try:
            page.get_by_text(tab, exact=True).first.click(timeout=1200)
            page.wait_for_timeout(800)
            return
        except PWTimeout:
            continue
        except Exception:
            return


# 页面内批量填写脚本：文本题按标题填、多选题勾选项，一次注入完成（省去逐条 RPC）
FILL_JS = """
(args) => {
    const { answers, choices } = args;
    const logs = [];
    const setVal = (el, val) => {
        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, val);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    };
    document.querySelectorAll('div.question').forEach(q => {
        const type = q.getAttribute('data-type') || '';
        const title = (q.querySelector('.question-title')?.innerText || '').trim();
        if (type === 'simple') {
            const hit = Object.keys(answers).find(k => title.includes(k));
            if (hit) {
                const el = q.querySelector('textarea, input');
                if (el) { setVal(el, answers[hit]); logs.push(`填 ${title}=${answers[hit]}`); }
            }
        } else if (type === 'checkbox') {
            q.querySelectorAll('div[role=checkbox]').forEach(opt => {
                const t = opt.innerText.trim();
                if (choices.includes(t) && opt.getAttribute('aria-checked') !== 'true') {
                    opt.click();
                    logs.push(`勾 ${title}=${t}`);
                }
            });
        }
    });
    return logs;
}
"""


def fill_form(page):
    """文本+多选一次 JS 注入完成；下拉题需展开菜单，单独用 Playwright 处理。"""
    answers = CONFIG["answers_by_title"]
    choices = list(map(str, CONFIG["checkbox_choices"]))

    # 文本题 + 多选题：页面内批量完成
    logs = page.evaluate(FILL_JS, {"answers": answers, "choices": choices})
    for line in logs:
        print(f"[填写] {line}")

    # 下拉题：逐题展开菜单选选项
    questions = page.locator("div.question[data-type=select]")
    for i in range(questions.count()):
        q = questions.nth(i)
        title = q.locator(".question-title").inner_text().strip()
        answer = next((v for k, v in answers.items() if k in title), None)
        if answer is None:
            continue
        current = q.locator(".dui-select-text").inner_text().strip()
        if current == str(answer):
            continue
        q.locator(".dui-select").first.click()
        # 菜单选项一渲染出来立刻点中，不做固定等待
        page.wait_for_function(
            """(ans) => {
                const li = [...document.querySelectorAll('li[role=option]')].find(e => e.innerText.trim() === ans);
                if (li) { li.click(); return true; }
                return false;
            }""",
            arg=str(answer),
            timeout=2000,
        )
        print(f"[填写] {title} = {answer}")


def submit(page) -> bool:
    # JS 直接定位并点击提交按钮，零超时等待
    clicked = page.evaluate(
        """() => {
            const b = [...document.querySelectorAll('button')].find(x => ['Submit','提交'].includes(x.innerText.trim()));
            if (b) { b.click(); return true; }
            return false;
        }"""
    )
    if not clicked:
        try:
            page.locator('button:has-text("Submit"), button:has-text("提交")').first.click(timeout=1500)
        except PWTimeout:
            body = page.locator("body").inner_text()
            if any(k in body for k in ["已暂停", "暂停收集", "已结束", "Modify my result"]):
                print("[错误] 表单已暂停/结束收集，或你已提交过（可修改已有结果）")
            else:
                print("[错误] 找不到提交按钮")
            return False
    # 一个循环里：Confirm 一弹出立即自动点，成功字样一出现即返回，提交不停顿
    try:
        page.wait_for_function(
            """() => {
                const t = document.body ? document.body.innerText : '';
                if (['提交成功','已提交','感谢您的','已收到','报名成功','Submitted','submitted','Thank'].some(k => t.includes(k))) return true;
                const c = [...document.querySelectorAll('button')].find(x => ['Confirm','确定','确认提交'].includes(x.innerText.trim()));
                if (c) c.click();
                return false;
            }""",
            timeout=4000,
        )
        return True
    except PWTimeout:
        return False


def refresh(page):
    """真正刷新页面。带 # 的链接用 goto 同地址不会重载，必须 reload。"""
    try:
        page.reload(timeout=10000, wait_until="domcontentloaded")
    except Exception:
        try:
            page.goto(CONFIG["form_url"], timeout=10000, wait_until="domcontentloaded")
        except Exception:
            pass
    page.wait_for_timeout(1200)  # 等页面渲染，避免误判开放


def main():
    attempt = 0

    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            CONFIG["user_data_dir"],
            headless=CONFIG["headless"],
            viewport={"width": 1280, "height": 900},
            args=["--disable-dev-shm-usage"],
        )
        if CONFIG["block_resources"]:
            browser.route(
                "**/*.{png,jpg,jpeg,gif,webp,svg,ico,woff,woff2,ttf,otf,mp4,mp3,wav}",
                lambda route: route.abort(),
            )
        page = browser.pages[0] if browser.pages else browser.new_page()

        # 提前预热：定时之前就把浏览器开好、页面加载好、切到填写页
        page.goto(CONFIG["form_url"], wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        ensure_fill_tab(page)
        print("[就绪] 浏览器已预热，等待开抢时间...", flush=True)

        wait_for_start()  # 到点前一直等待，准备时间为零
        deadline = time.time() + CONFIG["max_duration"]

        while time.time() < deadline:
            attempt += 1
            # 临近开放时间（前2分钟起）缩短监听窗口到1秒，提高刷新频率
            watch = CONFIG["watch_timeout"]
            if CONFIG.get("open_at"):
                open_ts = datetime.strptime(CONFIG["open_at"], "%Y-%m-%d %H:%M:%S").timestamp()
                if open_ts - 120 <= time.time():
                    watch = 1.0
            try:
                opened = page.evaluate(
                    WATCH_JS,
                    [watch * 1000, NOT_OPEN_KEYWORDS, CONFIG["checkbox_choices"]],
                )
            except Exception:
                opened = False

            if not opened:
                print(f"[第{attempt}轮] 未开放，刷新重试")
                if CONFIG["poll_interval"]:
                    time.sleep(CONFIG["poll_interval"])
                refresh(page)
                continue

            print(f"[第{attempt}轮] 表单开放！立即抢填")
            try:
                ensure_fill_tab(page)
                fill_form(page)
                if submit(page):
                    shot = os.path.join(
                        os.path.dirname(os.path.abspath(__file__)),
                        f"success_{datetime.now():%Y%m%d_%H%M%S}.png",
                    )
                    page.screenshot(path=shot, full_page=True)
                    print(f"[成功] 已提交，截图：{shot}")
                    break
                print("[失败] 未确认提交成功，刷新后重试")
            except Exception as e:
                print(f"[错误] 填写异常：{e}")
            # 重试前真正刷新页面，避免多选项被重复点击取消勾选
            refresh(page)
        else:
            print("[超时] 未成功，请检查配置或调整选择器")

        if not CONFIG["headless"]:
            input("按回车关闭浏览器...")
        browser.close()


if __name__ == "__main__":
    main()
