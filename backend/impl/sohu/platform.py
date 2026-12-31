"""
搜狐号平台实现 — 100% CloakBrowser。

创作中心入口：https://mp.sohu.com/
后台首页：https://mp.sohu.com/mpfe/v4/contentManagement/first/page
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from queue import Queue

from conf import BASE_DIR
from util._logger import get_channel_logger

from .._browser import create_browser_sync, create_context_sync
from .._utils import raise_if_page_closed, save_login_result
from ..base_platform import BasePlatform

logger = get_channel_logger("sohu")

SOHU_HOME_URL = "https://mp.sohu.com/"
SOHU_BACKEND_URL = "https://mp.sohu.com/mpfe/v4/contentManagement/first/page"
SOHU_ARTICLE_EDIT_URL = "https://mp.sohu.com/mpfe/v4/contentManagement/news/addarticle"
SOHU_ARTICLE_LIST_URL = "https://mp.sohu.com/mpfe/v4/contentManagement/news/articlelist"

SOHU_DECLARATION_OPTIONS = (
    "无需声明",
    "含有虚构演绎内容",
    "含有AI生成内容",
    "含有营销信息",
    "内容为转载",
    "内容为个人观点",
)


async def scrape_sohu_profile(page) -> tuple[str, str]:
    """从搜狐号后台页面抓取账号昵称与头像（宽兼容选择器，后续按实测后台 DOM 细化）。"""
    name = ""
    avatar = ""
    try:
        info = await page.evaluate("""() => {
            let name = '';
            let avatar = '';
            const nameSelectors = [
                '.user-name', '.account-name', '.mp-user-name', '.header-user-name',
                '[class*="userName"]', '[class*="user-name"]', '[class*="nick"]',
                '.author-name', '.mp-name',
            ];
            for (const sel of nameSelectors) {
                const el = document.querySelector(sel);
                if (el && el.innerText && el.innerText.trim()) {
                    const t = el.innerText.trim().split('\\n')[0].trim();
                    if (t && t.length <= 40 && !t.includes('登录')) {
                        name = t;
                        break;
                    }
                }
            }
            const avatarSelectors = [
                'img.user-pic', '.user-avatar img', '.account-avatar img', '.header-user img',
                '[class*="avatar"] img', 'header img[src*="sohu"]', 'header img[src*="itc.cn"]',
            ];
            for (const sel of avatarSelectors) {
                const img = document.querySelector(sel);
                if (img && img.src && img.src.startsWith('http')) {
                    avatar = img.src;
                    break;
                }
            }
            return { name, avatar };
        }""")
        name = (info.get("name") or "").strip()
        avatar = (info.get("avatar") or "").strip()
    except Exception as exc:
        logger.info("[sohu] profile scrape error: %s", exc)
    logger.info("[sohu] profile scraped - name=%r avatar=%s", name, avatar[:60] if avatar else "无")
    return name, avatar


class SohuPlatform(BasePlatform):
    platform_id = 22
    platform_key = "sohu"
    platform_name = "搜狐号"

    supports_cookie_import = True
    platform_cookie_domain = ".sohu.com"

    def _parse_cookie_to_storage_state(
        self, cookie_str: str
    ) -> tuple[list[dict], list[dict]]:
        cookies: list[dict] = []
        expires = time.time() + BasePlatform._IMPORT_COOKIE_EXPIRES_SECONDS
        for pair in cookie_str.split(";"):
            pair = pair.strip()
            if not pair or "=" not in pair:
                continue
            name, _, value = pair.partition("=")
            cookies.append({
                "name": name.strip(),
                "value": value.strip(),
                "domain": self.platform_cookie_domain,
                "path": "/",
                "expires": expires,
                "httpOnly": False,
                "secure": False,
                "sameSite": "Lax",
            })
        logger.info("[sohu] cookie 解析: %d 条, domain=%s", len(cookies), self.platform_cookie_domain)
        return cookies, []

    @staticmethod
    async def _is_logged_in(context, page) -> bool:
        """判断是否已完整登录并真正进入搜狐号业务后台（已通过 clientAuth 短信验证）。

        不能仅靠 URL 包含 /mpfe/ 判断：搜狐号进入 /mpfe/v4/contentManagement/first/page 后
        会异步校验设备安全态，未通过时 1~3 秒后才前端跳转到 /mpfe/v4/clientAuth。
        因此必须同时确认：
        1) URL 处于 mp.sohu.com/mpfe/ 且不含 clientauth / login
        2) 页面未出现安全中心/短信验证提示
        3) 真正的后台业务内容（如「内容管理」「发布内容」「写文章」「数据概览」等）已渲染
        """
        try:
            url = (page.url or "").lower()
            if "clientauth" in url or "/login" in url:
                return False
            if "mp.sohu.com/mpfe/" not in url:
                return False
            ready = await page.evaluate("""() => {
                const txt = document.body ? (document.body.innerText || '') : '';
                if (!txt) return false;
                if (txt.includes('短信验证') || txt.includes('安全中心') || txt.includes('获取验证码')) {
                    return false;
                }
                const backendMarks = ['内容管理', '发布内容', '写文章', '文章管理', '内容列表', '发布文章'];
                return backendMarks.some(k => txt.includes(k));
            }""")
            return bool(ready)
        except Exception:
            pass
        return False

    @staticmethod
    async def _has_passport_cookie(context, page) -> bool:
        """判断是否已完成第一步通行证登录（此时可能还在首页，需要跳转后台触发/跳过 clientAuth）。"""
        try:
            cookies = await context.cookies(["https://mp.sohu.com", "https://www.sohu.com"])
            cookie_names = {c.get("name") for c in cookies if c.get("value")}
            if bool({"ppinf", "pprdig"} & cookie_names) and await page.locator(".login-btn").count() == 0:
                return True
        except Exception:
            pass
        return False

    # ------------------------------------------------------------------
    # login — 弹有头浏览器，支持账号密码 / 手机验证码 / 微信QQ微博登录
    # ------------------------------------------------------------------

    async def login(self, id: str, status_queue: Queue, account_id=None) -> None:
        logger.info("=" * 60)
        logger.info("[登录] 开始搜狐号登录流程")
        logger.info("=" * 60)

        browser = await self.create_browser(login_mode=True)
        success = False
        try:
            context = await self.create_context(browser)
            try:
                page = await context.new_page()
                logger.info("[登录] 正在打开搜狐号首页...")
                await page.goto(SOHU_HOME_URL, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(3)

                if not await self._is_logged_in(context, page):
                    # 自动点开「登录/注册」弹窗，方便用户直接输入手机号/密码或选择第三方登录
                    try:
                        login_btn = page.locator(".login-btn").first
                        if await login_btn.count() > 0:
                            await login_btn.click(timeout=5000)
                            await asyncio.sleep(1.5)
                    except Exception as exc:
                        logger.info("[登录] 自动点击登录按钮跳过: %s", exc)

                    status_queue.put(
                        json.dumps({"tip": "请在弹出的浏览器窗口中完成搜狐号登录（如出现安全中心短信验证，请一并完成）"})
                    )

                    logger.info("[登录] 等待用户在浏览器完成搜狐号登录及安全验证...")
                    max_wait = 300
                    start_time = asyncio.get_event_loop().time()
                    jumped_backend = False
                    while (asyncio.get_event_loop().time() - start_time) < max_wait:
                        raise_if_page_closed(page, action="登录")
                        if await self._is_logged_in(context, page):
                            # 稳定等待 3s，确保后台菜单已稳定渲染且未被异步重定向到 clientAuth
                            await asyncio.sleep(3)
                            if await self._is_logged_in(context, page):
                                logger.info("[登录] 检测到已进入搜狐号后台: %s", page.url)
                                break
                        elif not jumped_backend and await self._has_passport_cookie(context, page):
                            jumped_backend = True
                            logger.info("[登录] 已检测到搜狐通行证，跳转创作者后台检查是否需要安全验证...")
                            try:
                                await page.goto(SOHU_BACKEND_URL, wait_until="domcontentloaded", timeout=20000)
                                await asyncio.sleep(2)
                            except Exception as exc:
                                logger.info("[登录] 跳转后台异常: %s", exc)
                        await asyncio.sleep(1.5)
                    else:
                        raise TimeoutError("搜狐号登录超时（5分钟内未完成登录或安全验证）")

                logger.info("[登录] 正在保存搜狐号登录态与账号信息...")
                await save_login_result(
                    context,
                    page,
                    platform_id=self.platform_id,
                    platform_name=self.platform_name,
                    status_queue=status_queue,
                    scrape_fn=scrape_sohu_profile,
                    account_id=account_id,
                )
                logger.info("[登录] 搜狐号登录流程完成!")
                success = True
            finally:
                await context.close()
        finally:
            if success:
                await browser.close()

    # ------------------------------------------------------------------
    # check_cookie — 校验搜狐号 Cookie 是否仍可进入创作者后台
    # ------------------------------------------------------------------

    async def check_cookie(self, cookie_file: str) -> bool:
        logger.info("[Cookie检查] 开始检查搜狐号 cookie 有效性: %s", cookie_file)
        cookie_path = str(Path(BASE_DIR / "cookiesFile" / cookie_file))
        browser = await self.create_browser(headless=True)
        try:
            context = await self.create_context(browser, storage_state=cookie_path)
            try:
                page = await context.new_page()
                await page.goto(SOHU_BACKEND_URL, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)
                if await self._is_logged_in(context, page):
                    logger.info("[Cookie检查] 搜狐号 Cookie 有效, url=%s", page.url)
                    return True
                logger.warning("[Cookie检查] 搜狐号 Cookie 无效, url=%s", page.url)
                return False
            finally:
                await context.close()
        finally:
            await browser.close()

    # ------------------------------------------------------------------
    # sync_profile — 同步搜狐号昵称与头像
    # ------------------------------------------------------------------

    async def sync_profile(self, cookie_file: str) -> dict:
        logger.info("[同步资料] 开始同步搜狐号资料: %s", cookie_file)
        cookie_path = str(Path(BASE_DIR / "cookiesFile" / cookie_file))
        browser = await self.create_browser(headless=True)
        try:
            context = await self.create_context(browser, storage_state=cookie_path)
            try:
                page = await context.new_page()
                await page.goto(SOHU_BACKEND_URL, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)
                name, avatar = await scrape_sohu_profile(page)
                if await self._is_logged_in(context, page):
                    try:
                        await context.storage_state(path=cookie_path)
                    except Exception:
                        pass
                return {"name": name, "avatar": avatar, "stats": []}
            finally:
                await context.close()
        finally:
            await browser.close()

    # ------------------------------------------------------------------
    # open_creator_center — 打开搜狐号创作者后台
    # ------------------------------------------------------------------

    async def open_creator_center(self, cookie_file: str) -> None:
        cookie_path = str(Path(BASE_DIR / "cookiesFile" / cookie_file))

        def _launch():
            browser = create_browser_sync(headless=False, login_mode=True)
            context = create_context_sync(browser, storage_state=cookie_path)
            page = context.new_page()
            page.goto(SOHU_BACKEND_URL, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_event("close", timeout=0)
            except Exception:
                pass
            try:
                context.close()
                browser.close()
            except Exception:
                pass

        threading.Thread(target=_launch, daemon=True).start()

    # ------------------------------------------------------------------
    # Article publish (搜狐号文章/图文发布)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_article_blocks(html_str: str) -> list[tuple[str, str]]:
        """把文章富文本 HTML 按顺序拆解为 ('text', 段落文本) 与 ('img', 图片src) 列表。"""
        from html.parser import HTMLParser

        blocks: list[tuple[str, str]] = []
        buf: list[str] = []
        drop_depth = 0
        block_tags = {
            "p", "div", "h1", "h2", "h3", "h4", "h5", "h6",
            "li", "blockquote", "pre", "section", "article", "tr",
        }

        def flush_text():
            text = "".join(buf).strip()
            buf.clear()
            if text:
                blocks.append(("text", text))

        class _Parser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                nonlocal drop_depth
                t = tag.lower()
                if t in ("script", "style"):
                    drop_depth += 1
                    return
                if drop_depth:
                    return
                if t == "img":
                    flush_text()
                    src = (dict(attrs).get("src") or "").strip()
                    if src:
                        blocks.append(("img", src))
                elif t == "br":
                    flush_text()
                elif t in block_tags and buf:
                    flush_text()

            def handle_startendtag(self, tag, attrs):
                self.handle_starttag(tag, attrs)

            def handle_endtag(self, tag):
                nonlocal drop_depth
                t = tag.lower()
                if t in ("script", "style"):
                    if drop_depth:
                        drop_depth -= 1
                    return
                if drop_depth:
                    return
                if t in block_tags:
                    flush_text()

            def handle_data(self, data):
                if drop_depth:
                    return
                cleaned = data.replace("\r", "")
                if cleaned:
                    buf.append(cleaned)

        parser = _Parser(convert_charrefs=True)
        parser.feed(html_str or "")
        parser.close()
        flush_text()
        return blocks

    @staticmethod
    def _resolve_article_image_path(src: str) -> str:
        from urllib.parse import unquote, urlparse
        from storage import resolve_material_path

        raw = (src or "").strip()
        if not raw:
            return ""
        p = Path(raw)
        if p.is_file():
            return str(p)
        path_part = urlparse(raw).path if "://" in raw else raw
        path_part = unquote(path_part)
        prefix = "/api/materials/file/"
        if prefix in path_part:
            stored = path_part.split(prefix, 1)[1].lstrip("/")
            resolved = resolve_material_path(stored)
            if resolved and Path(resolved).is_file():
                return resolved
        resolved = resolve_material_path(raw)
        if resolved and Path(resolved).is_file():
            return resolved
        return ""

    @staticmethod
    async def _dismiss_guides(page) -> None:
        """关闭搜狐号编辑器的新手引导气泡（表格/Markdown/标签等）。"""
        for _ in range(5):
            dismissed = False
            for txt in ("我知道了", "下一步", "完成", "跳过"):
                btn = page.get_by_text(txt, exact=True).first
                try:
                    if await btn.count() > 0 and await btn.is_visible():
                        await btn.click(timeout=1500)
                        await asyncio.sleep(0.3)
                        dismissed = True
                except Exception:
                    pass
            if not dismissed:
                break

    def publish_article(
        self,
        title: str,
        html: str,
        account_file: list[str] | str,
        cover_path: str = "",
        digest: str = "",
        creation_declaration: str = "无需声明",
        sohu_login_required: bool = False,
        is_draft: bool = False,
        dry_run: bool = False,
        **kwargs,
    ) -> bool:
        """发布搜狐号图文文章（https://mp.sohu.com/mpfe/v4/contentManagement/news/addarticle）。

        - 标题要求 5-72 字；不足 5 字时自动从正文首段补齐。
        - 创作声明（必选声明）必填，默认选「无需声明」。
        - 封面未传时保持留空（搜狐号自动从文中摘取图片作为封面）。
        - dry_run=True 或 is_draft=True：点击「存草稿」并确认 /news/draft/v2 返回 success=true。
        """
        from .._manual_review import (
            manual_review_enabled,
            pause_after_input,
            wait_for_manual_publish,
        )
        from .._utils import get_account_name_by_cookie_file
        from util._logger import bind_account_name

        cookie_list = [account_file] if isinstance(account_file, str) else list(account_file or [])
        if not cookie_list:
            raise ValueError("缺少搜狐号账号 Cookie 文件")
        cookie_name = cookie_list[0]
        cookie_path = str(Path(BASE_DIR / "cookiesFile" / cookie_name))

        acc_name = get_account_name_by_cookie_file(cookie_name) or Path(cookie_name).stem
        bind_account_name(acc_name)

        blocks = self._parse_article_blocks(html)
        if not blocks:
            raise ValueError("搜狐号文章正文内容为空")

        def _sohu_title_len(s: str) -> float:
            """搜狐号标题长度按汉字=1、ASCII半角=0.5 计，要求 5-72 字。"""
            return sum(0.5 if ord(ch) < 128 else 1.0 for ch in s)

        eff_title = (title or "").strip()
        if _sohu_title_len(eff_title) < 5:
            first_text = next((v for t, v in blocks if t == "text" and v), "")
            if first_text:
                eff_title = f"{eff_title} {first_text}".strip() if eff_title else first_text
        if _sohu_title_len(eff_title) < 5:
            eff_title = f"{eff_title} 精彩图文分享".strip()
        eff_title = eff_title[:72]

        eff_decl = (creation_declaration or "").strip() or "无需声明"
        if eff_decl not in SOHU_DECLARATION_OPTIONS:
            eff_decl = "无需声明"

        async def _run() -> bool:
            save_as_draft = bool(dry_run or is_draft)
            use_headless = not manual_review_enabled()
            browser = await self.create_browser(headless=use_headless)
            try:
                context = await self.create_context(browser, storage_state=cookie_path)
                page = await context.new_page()
                await page.set_viewport_size({"width": 1440, "height": 900})

                await page.goto(
                    SOHU_ARTICLE_EDIT_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await asyncio.sleep(4)

                url_low = (page.url or "").lower()
                if "clientauth" in url_low:
                    raise RuntimeError("搜狐号触发安全中心短信验证，请到账号管理重新登录完成短信验证")
                if "mp.sohu.com/mpfe/" not in url_low or await page.locator(".login-btn").count() > 0:
                    raise RuntimeError("搜狐号登录态已失效，请重新登录账号")

                await self._dismiss_guides(page)

                # 1) 填写标题（5-72字）
                title_el = page.locator('input[placeholder*="请输入标题"]').first
                await title_el.wait_for(state="visible", timeout=15000)
                await title_el.fill(eff_title)
                await asyncio.sleep(0.3)
                logger.info("[sohu article] 已填写标题: %s", eff_title)

                # 2) 按顺序写入正文文本与图片
                editor = page.locator(".ql-editor").first
                await editor.wait_for(state="visible", timeout=15000)
                await editor.click()
                await asyncio.sleep(0.3)

                img_btn = page.locator("button.ql-image, .ql-image").first
                uploaded_imgs = 0
                for btype, bval in blocks:
                    if btype == "text":
                        await page.keyboard.insert_text(bval)
                        await page.keyboard.press("Enter")
                        await asyncio.sleep(0.15)
                    elif btype == "img":
                        local_img = self._resolve_article_image_path(bval)
                        if not local_img:
                            logger.warning("[sohu article] 跳过无法解析的正文图片: %s", bval)
                            continue
                        try:
                            await self._dismiss_guides(page)
                            await img_btn.click(timeout=5000)
                            await asyncio.sleep(0.8)
                            file_inp = page.locator('.win-mask input[type="file"], input[type="file"]').first
                            async with page.expect_response(
                                lambda r: "/outerUpload/image/file" in r.url and r.request.method == "POST",
                                timeout=25000,
                            ):
                                await file_inp.set_input_files(local_img)
                            await asyncio.sleep(1.0)
                            ok_btn = page.locator(".win-mask").get_by_text("确定", exact=True).first
                            await ok_btn.click(timeout=8000)
                            await asyncio.sleep(1.0)
                            uploaded_imgs += 1
                            await editor.click()
                            await page.keyboard.press("Control+End")
                            await page.keyboard.press("Enter")
                            await asyncio.sleep(0.2)
                        except Exception as exc:
                            logger.warning("[sohu article] 上传正文图片失败 (%s): %s", local_img, exc)
                            # 兜底关闭可能残留的上传弹窗
                            try:
                                cancel_btn = page.locator(".win-mask").get_by_text("取消", exact=True).first
                                if await cancel_btn.count() > 0 and await cancel_btn.is_visible():
                                    await cancel_btn.click(timeout=2000)
                            except Exception:
                                pass

                logger.info(
                    "[sohu article] 正文写入完成: 共 %d 块, 成功上传图片 %d 张",
                    len(blocks),
                    uploaded_imgs,
                )

                # 3) 填写摘要（如传入）
                if digest and digest.strip():
                    try:
                        abs_el = page.locator("textarea.abstract-main-textarea").first
                        if await abs_el.count() > 0:
                            await abs_el.scroll_into_view_if_needed()
                            await abs_el.fill(digest.strip()[:120])
                    except Exception as exc:
                        logger.warning("[sohu article] 填写摘要失败: %s", exc)

                # 4) 滚到创作声明区域，勾选必选声明（必填）
                await self._dismiss_guides(page)
                try:
                    decl_radio = page.locator("label.el-radio", has_text=eff_decl).first
                    await decl_radio.scroll_into_view_if_needed()
                    await asyncio.sleep(0.3)
                    await decl_radio.click(timeout=5000)
                    await asyncio.sleep(0.3)
                    logger.info("[sohu article] 已选择必选声明: %s", eff_decl)
                except Exception as exc:
                    logger.warning("[sohu article] 选择必选声明(%s)失败: %s", eff_decl, exc)

                # 5) 可见范围：必须登录才能查看全文
                if sohu_login_required:
                    try:
                        cb = page.get_by_text("必须登录才能查看全文", exact=False).first
                        await cb.click(timeout=3000)
                    except Exception as exc:
                        logger.warning("[sohu article] 勾选仅登录可见失败: %s", exc)

                # 提交前截图
                try:
                    log_dir = Path(BASE_DIR) / "logs"
                    log_dir.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(
                        path=str(log_dir / "sohu_article_before_submit.png"),
                        full_page=False,
                    )
                except Exception:
                    pass

                if manual_review_enabled() and not save_as_draft:
                    await pause_after_input(page, "sohu")
                    return await wait_for_manual_publish(page, "sohu")

                # 6) 存草稿 或 正式发布
                if save_as_draft:
                    draft_btn = page.locator('li[report-attr*="commitdraft"]').first
                    if await draft_btn.count() == 0:
                        draft_btn = page.get_by_text("存草稿", exact=True).first
                    api_result = {}
                    try:
                        async with page.expect_response(
                            lambda r: "/news/draft/" in r.url and r.request.method == "POST",
                            timeout=15000,
                        ) as resp_info:
                            await draft_btn.click(timeout=8000)
                        api_result = await (await resp_info.value).json()
                    except Exception as exc:
                        logger.warning("[sohu article] 等待存草稿响应异常: %s", exc)

                    if api_result:
                        if api_result.get("success") is True or api_result.get("code") == 2000000:
                            logger.info("[sohu article] 已保存为草稿: data=%s", api_result.get("data"))
                            return True
                        raise RuntimeError(
                            f"搜狐号存草稿失败: code={api_result.get('code')} {api_result.get('msg', '')}"
                        )
                    await asyncio.sleep(2)
                    return True

                # 正式发布（部分文章如不足 200 字会弹出 .win-mask 二次确认框「确认发布文章么？→ 确定」）
                pub_btn = page.locator('li[report-attr*="content-button-commit"]').first
                if await pub_btn.count() == 0:
                    pub_btn = page.locator("li.publish-report-btn", has_text="发布").first
                if await pub_btn.count() == 0:
                    pub_btn = page.get_by_text("发布", exact=True).first

                pub_captured = {"body": None, "url": ""}

                async def _capture_pub_resp(resp):
                    url = resp.url or ""
                    if (
                        resp.request.method in ("POST", "PUT")
                        and "/mpbp/bp/news/" in url
                        and "/draft" not in url
                        and "/users/news" not in url
                    ):
                        try:
                            pub_captured["body"] = await resp.json()
                            pub_captured["url"] = url
                        except Exception:
                            pass

                page.on("response", lambda r: asyncio.create_task(_capture_pub_resp(r)))

                await pub_btn.click(timeout=8000)
                await asyncio.sleep(1.5)

                # 检测二次确认弹窗（如「确认发布文章么？」）并点「确定」
                for _ in range(3):
                    if pub_captured["body"] is not None:
                        break
                    confirm_btn = page.locator(".win-mask").get_by_text("确定", exact=True).first
                    try:
                        if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                            logger.info("[sohu article] 检测到发布二次确认弹窗，点击「确定」")
                            await confirm_btn.click(timeout=5000)
                            await asyncio.sleep(1.5)
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(0.5)

                # 等待发布 API 响应或页面跳转（最长 20s；若弹出错误 toast 立即抛出）
                deadline = asyncio.get_event_loop().time() + 20
                while asyncio.get_event_loop().time() < deadline:
                    if pub_captured["body"] is not None:
                        break
                    if "addarticle" not in (page.url or "").lower():
                        break
                    try:
                        err_toast = page.locator(".el-message--error .el-message__content").first
                        if await err_toast.count() > 0 and await err_toast.is_visible():
                            toast_txt = (await err_toast.inner_text()).strip()
                            if toast_txt:
                                raise RuntimeError(f"搜狐号页面校验提示: {toast_txt}")
                    except RuntimeError:
                        raise
                    except Exception:
                        pass
                    await asyncio.sleep(0.5)

                pub_result = pub_captured["body"]
                if pub_result:
                    if pub_result.get("success") is True or pub_result.get("code") == 2000000:
                        logger.info(
                            "[sohu article] 文章发布成功 (%s): data=%s",
                            pub_captured["url"],
                            pub_result.get("data"),
                        )
                        return True
                    raise RuntimeError(
                        f"搜狐号文章发布失败: code={pub_result.get('code')} {pub_result.get('msg', '')}"
                    )

                await asyncio.sleep(2)
                if "addarticle" not in (page.url or "").lower():
                    logger.info("[sohu article] 页面已跳转至 %s，视为发布成功", page.url)
                    return True
                raise RuntimeError("点击发布后未确认到成功响应，请检查搜狐号每日发文上限或必填项提示")
            finally:
                try:
                    await self.close_browser(browser)
                except Exception:
                    pass

        return asyncio.run(_run())

    # ------------------------------------------------------------------
    # List works (作品列表抓取)
    # ------------------------------------------------------------------

    async def list_works(
        self, cookie_file: str, limit: int = 20, work_type: str = ""
    ) -> list[dict]:
        """抓取搜狐号内容管理列表，返回文章链接用于 work_stats_sync 回链。"""
        if work_type and work_type != "article":
            return []

        cookie_path = str(Path(BASE_DIR / "cookiesFile" / cookie_file))
        browser = await self.create_browser(headless=True)
        try:
            context = await self.create_context(browser, storage_state=cookie_path)
            page = await context.new_page()
            captured_aid = {"val": ""}
            captured_news = {"body": None}
            captured_headers = {}

            async def _on_resp(resp):
                url = resp.url or ""
                if "accountId=" in url and not captured_aid["val"]:
                    from urllib.parse import parse_qs, urlparse
                    qs = parse_qs(urlparse(url).query)
                    if qs.get("accountId"):
                        captured_aid["val"] = qs["accountId"][0]
                if "/mpbp/bp/news/v4/users/news?" in url and resp.status == 200:
                    try:
                        hdrs = resp.request.headers or {}
                        for hk in ("sp-cm", "dv-id", "x-requested-with"):
                            if hdrs.get(hk):
                                captured_headers[hk] = hdrs[hk]
                        captured_news["body"] = await resp.json()
                    except Exception:
                        pass

            page.on("response", lambda r: asyncio.create_task(_on_resp(r)))
            try:
                await page.goto(
                    SOHU_ARTICLE_LIST_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await asyncio.sleep(4)
                if not await self._is_logged_in(context, page):
                    logger.info("[sohu list_works] cookie 失效或触发安全验证, url=%s", page.url)
                    return []

                body = captured_news["body"]
                aid = captured_aid["val"]
                ps = max(1, min(int(limit or 20), 50))
                if (not body or ps > 10) and aid and captured_headers:
                    extra_body = await page.evaluate(
                        """async ({aid, ps, headers}) => {
                            const url = `/mpbp/bp/news/v4/users/news?psize=${ps}&newsType=0&statusType=1&columnId=&pno=1&streamId=&accountId=${aid}`;
                            const r = await fetch(url, {credentials: 'include', headers});
                            return await r.json();
                        }""",
                        {"aid": aid, "ps": ps, "headers": captured_headers},
                    )
                    if isinstance(extra_body, dict) and (extra_body.get("success") or extra_body.get("data")):
                        body = extra_body

                if not isinstance(body, dict):
                    return []
                data = body.get("data") or {}
                raw_items = (
                    data.get("news")
                    or data.get("list")
                    or data.get("content")
                    or data.get("newsList")
                    or (data if isinstance(data, list) else [])
                )

                from datetime import datetime

                works = []
                for it in raw_items or []:
                    if not isinstance(it, dict):
                        continue
                    wid = str(it.get("id") or it.get("newsId") or "").strip()
                    if not wid:
                        continue
                    item_aid = str(it.get("accountId") or it.get("authorId") or aid or "").strip()
                    url = (it.get("url") or it.get("pcUrl") or it.get("articleUrl") or "").strip()
                    if url.startswith("//"):
                        url = "https:" + url
                    elif not url and item_aid:
                        url = f"https://www.sohu.com/a/{wid}_{item_aid}"

                    pub_ts = (
                        it.get("postTime")
                        or it.get("publicTime")
                        or it.get("publishTime")
                        or it.get("createdTime")
                        or it.get("modifiedTime")
                        or ""
                    )
                    pub_time = ""
                    if isinstance(pub_ts, (int, float)) and pub_ts > 0:
                        ts_sec = pub_ts / 1000.0 if pub_ts > 1e12 else pub_ts
                        try:
                            pub_time = datetime.fromtimestamp(ts_sec).strftime("%Y-%m-%d %H:%M")
                        except Exception:
                            pub_time = ""
                    elif isinstance(pub_ts, str):
                        pub_time = pub_ts[:16]

                    works.append({
                        "work_id": wid,
                        "work_type": "article",
                        "title": (it.get("title") or "").strip(),
                        "publish_time": pub_time,
                        "url": url,
                        "views": it.get("pv") if it.get("pv") is not None else (it.get("readCount") or it.get("viewCount")),
                        "likes": it.get("likeCount") or it.get("praiseCount"),
                        "favorites": it.get("collectCount"),
                        "comments": it.get("cmt") if it.get("cmt") is not None else it.get("commentCount"),
                        "share": it.get("shareCount"),
                    })
                logger.info("[sohu list_works] 抓到 %d 篇文章", len(works))
                return works
            except Exception as exc:
                logger.info("[sohu list_works] 抓取失败: %s", exc)
                return []
            finally:
                try:
                    await page.close()
                    await context.close()
                except Exception:
                    pass
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # publish_video — 占位（当前阶段优先接入图文发布）
    # ------------------------------------------------------------------

    def publish_video(self, **kwargs) -> bool:
        raise NotImplementedError("搜狐号暂未接入视频发布，请使用图文/文章发布功能")
