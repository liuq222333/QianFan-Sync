"""淘宝光合「批量发布」页面（huodong.taobao.com iframe）适配层。

所有页面选择器、交互步骤、结果解析都集中在这里，页面改版时只改这个文件。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from . import interaction

from playwright.sync_api import Error as BrowserError

BATCH_URL = "https://creator.guanghe.taobao.com/page/unify/creation-tool/batch-publish"


class PageError(RuntimeError):
    pass


DECLARATION_OPTIONS = [
    "内容无需标注",
    "含AI生成内容",
    "含虚构演绎内容",
    "内容为转载",
    "个人观点，仅供参考",
    "内容含营销信息",
]

_TITLE_PLACEHOLDER = "加个标题让内容更吸引人"
_VIDEO_EXT_RE = r"(?:mp4|mov|m4v|flv|wmv|avi|mkv|mpg|mpeg|ts|3gp|vob|rmvb|f4v|m2t|mts)"
# 上传视频后页面会异步生成「智能封面图」，生成期间提交可能因封面未就绪失败；提交前等待其结束
COVER_READY_TIMEOUT = 180.0


@dataclass
class PublishOutcome:
    success_count: int = 0
    fail_count: int = 0
    messages: list[str] = field(default_factory=list)
    # 发布接口逐条返回的结果：[{"title": 作品文本, "request_id": 业务请求 id, "video_file_id": 文件 id, "id": 视频id}]
    published: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.success_count > 0 and self.fail_count == 0 and not self.messages


_PUBLISH_URL_MARK = "mtop.taobao.media.guang.pcpublish.publish/1.0/"
_TMD_URL_MARK = "_____tmd_____"


def parse_publish_request_body(post_data: str) -> dict | None:
    """从 publish 接口的 POST body 里取作品文本与业务 requestId（用于对应到具体视频）。"""
    if not post_data:
        return None
    try:
        if post_data.lstrip().startswith("{"):
            outer = json.loads(post_data)
            outer = outer.get("data", outer)
            if isinstance(outer, str):
                outer = json.loads(outer)
        else:
            form = urllib.parse.parse_qs(post_data, keep_blank_values=True)
            outer = json.loads((form.get("data") or [""])[0] or "{}")
        inner = outer.get("request")
        if isinstance(inner, str):
            inner = json.loads(inner)
    except (ValueError, TypeError, AttributeError):
        return None
    if not isinstance(inner, dict):
        return None
    texts = list(dict.fromkeys(urllib.parse.unquote(inner[k]).strip()
                               for k in ("titleRaw", "title", "shortTitle")
                               if isinstance(inner.get(k), str) and inner[k].strip()))
    video = inner.get("video")
    return {
        "title": texts[0] if texts else "",
        "texts": texts,
        "request_id": str(inner.get("requestId") or ""),
        "video_file_id": str(video.get("fileId") or "") if isinstance(video, dict) else "",
    }


def parse_publish_response_id(body: str) -> str:
    """从 publish 接口响应体取视频 id（data.result）；取不到或非成功返回空串。"""
    if not body:
        return ""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    ret = data.get("ret") or []
    if isinstance(ret, str):
        ret = [ret]
    if not isinstance(ret, list) or not any(str(r).startswith("SUCCESS") for r in ret):
        return ""
    payload = data.get("data")
    if not isinstance(payload, dict):
        return ""
    result = payload.get("result", payload)
    if isinstance(result, list):
        result = result[0] if len(result) == 1 else None
    if isinstance(result, dict):
        result = result.get("videoId") or result.get("videoID")
    text = str(result or "").strip()
    return text if text.isascii() and text.isdigit() and text.strip("0") else ""


@dataclass
class UploadOutcome:
    """上传结果：uploaded 为成功「已上传」的文件状态，failed 为页面提示上传失败并已从列表移除的条目。"""

    uploaded: dict[str, str] = field(default_factory=dict)
    failed: list[dict] = field(default_factory=list)


class BatchPublishPage:
    """千帆浏览器中的光合批量页，所有输入及文件上传均通过 Playwright。"""

    # 顶层 creator 页面当前处于哪种形态：
    # landing = 落地页（带上传拖拽区）；dialog = 批量发布弹窗已打开；load_failed = 页面资源加载失败
    _TOP_STATE_JS = """
    (() => {
      const f = [...document.querySelectorAll('iframe')].find(f => (f.src || '').startsWith('https://huodong.taobao.com/') && f.src.includes('gg-batch-video'));
      if (f) {
        const r = f.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return 'dialog';
      }
      if (document.querySelector('.next-upload-dragable input[type=file]')) return 'landing';
      const text = (document.body ? document.body.innerText : '');
      if (text.indexOf('加载失败') >= 0 || text.indexOf('remoteEntryExports') >= 0
          || text.indexOf('Failed to fetch') >= 0) return 'load_failed';
      return 'loading';
    })()
    """

    def __init__(self, page):
        self.page = page
        self.published = []

    def open(self):
        self.page.goto(BATCH_URL, wait_until="domcontentloaded", timeout=60000)
        return self.wait_ready()

    def _try_iframe_context(self):
        for frame in self.page.frames:
            if frame.url.startswith("https://huodong.taobao.com/") and "gg-batch-video" in frame.url:
                try:
                    if frame.evaluate("!!document.querySelector('.batchVideoOutWrap')"):
                        return frame
                except BrowserError:
                    continue
        return None

    def _eval_frame(self, expression):
        frame = self._try_iframe_context()
        if not frame:
            raise PageError("未找到光合批量发布表单")
        try:
            return frame.evaluate(expression)
        except BrowserError as exc:
            raise PageError(str(exc)) from exc

    def _eval_top(self, expression):
        try:
            return self.page.evaluate(expression)
        except BrowserError as exc:
            raise PageError(str(exc)) from exc

    def _click(self, x, y):
        interaction.check_cancel()
        self.page.mouse.click(x, y)
        interaction.clicked()

    def _record_response(self, response):
        if _PUBLISH_URL_MARK.rstrip("/") not in response.url.lower() or _TMD_URL_MARK in response.url:
            return
        try:
            data = parse_publish_request_body(response.request.post_data)
            vid = parse_publish_response_id(response.text())
            if data and vid:
                self.published.append(dict(data, id=vid))
        except BrowserError:
            # 响应不可读时仍需等待页面结果，不能凭顺序回填。
            return

    # 落地页稳定检测：文档加载完成，且上传 input 连续两次是同一个仍在文档里的节点
    _LANDING_PROBE_JS = """
    (() => {
      const el = document.querySelector('.next-upload-dragable input[type=file]')
        || document.querySelector('.next-upload-inner input[type=file]');
      if (!el || !el.isConnected) return 'missing';
      if (document.readyState !== 'complete') return 'loading';
      if (window.__qfUploadProbe !== el) {
        window.__qfUploadProbe = el;
        return 'changed';
      }
      return 'stable';
    })()
    """

    def _landing_stable(self) -> bool:
        """落地页要文档加载完成且上传控件连续两次是同一节点才认为就绪。

        页面刚出现上传 input 时内容可能还在加载，随后 React 重渲染会替换节点，
        立刻取句柄注入文件会报 Object id doesn't reference a Node。
        """
        try:
            return self._eval_top(self._LANDING_PROBE_JS) == "stable"
        except PageError:
            return False

    def _top_state(self) -> str | None:
        try:
            return self._eval_top(self._TOP_STATE_JS)
        except PageError:
            return None  # 顶层文档导航中，忽略本次

    def wait_ready(self, timeout: float = 90.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self._top_state()
            if not self.page.url.startswith("https://creator.guanghe.taobao.com/"):
                raise PageError("光合登录失效，请在账号管理重新登录")
            if state == "load_failed":
                raise PageError("批量发布页面加载失败（页面提示模块/资源加载失败）")
            if state == "landing":
                if self._landing_stable():
                    return "landing"
            if state == "dialog" and self._try_iframe_context() is not None:
                return "dialog"
            interaction.pause(0.4)
        raise PageError("批量发布页面加载超时")

    # ---------------- 基础求值 ----------------

    def _frame_click_point(self, js_locate: str, fy: float = 0.5) -> tuple[float, float]:
        """js_locate 返回 iframe 内元素；本方法滚动到可见后换算成 target 视口坐标。

        y 按 fy 比例（默认垂直居中）。iframe 页面可能比可视区宽而出现横向滚动，左侧固定栏
        （如视频列表）会盖住表单左半边，所以候选点优先「左侧偏内」但在多个候选点里挑一个
        elementFromPoint 确实命中该元素（或其内部）的位置，避免点到遮挡层上。
        """
        interaction.before_click()
        local = self._eval_frame(f"""
        (() => {{
          const el = {js_locate};
          if (!el || el.disabled || el.getAttribute("aria-disabled") === "true") return null;
          el.scrollIntoView({{ block: 'center', inline: 'center' }});
          const r = el.getBoundingClientRect();
          const vw = window.innerWidth, vh = window.innerHeight;
          const l = Math.max(r.left, 0), t = Math.max(r.top, 0);
          const rr = Math.min(r.right, vw), bb = Math.min(r.bottom, vh);
          if (rr <= l || bb <= t) return null;
          const xs = [
            l + Math.min((rr - l) / 2, 80), (l + rr) / 2,
            l + (rr - l) * 0.25, l + (rr - l) * 0.75, rr - 24,
          ];
          const ys = [
            t + (bb - t) * {fy}, (t + bb) / 2,
            t + (bb - t) * 0.25, t + (bb - t) * 0.75,
          ];
          for (const y of ys) {{
            for (const x of xs) {{
              if (x < 0 || y < 0 || x >= vw || y >= vh) continue;
              const hit = document.elementFromPoint(x, y);
              if (hit && (hit === el || el.contains(hit))) return {{ x: x, y: y }};
            }}
          }}
          return null;
        }})()
        """)
        if not local:
            raise PageError("页面元素不存在、被遮挡或已禁用，已停止点击")
        offset = self._eval_top("""
        (() => {
          const f = [...document.querySelectorAll('iframe')].find(f => (f.src || '').startsWith('https://huodong.taobao.com/') && f.src.includes('gg-batch-video'));
          if (!f) return null;
          const r0 = f.getBoundingClientRect();
          if (r0.top < 0 || r0.bottom > window.innerHeight) f.scrollIntoView({ block: 'center' });
          const r = f.getBoundingClientRect();
          return { x: r.left + f.clientLeft, y: r.top + f.clientTop };
        })()
        """)
        if not offset:
            raise PageError("找不到发布页 iframe 元素")
        x, y = float(local["x"]) + float(offset["x"]), float(local["y"]) + float(offset["y"])
        if not self._eval_top(f"""(() => {{
            const hit = document.elementFromPoint({x}, {y});
            return hit?.tagName === 'IFRAME' && hit.src.startsWith('https://huodong.taobao.com/');
        }})()"""):
            raise PageError("批量发布区域被遮挡，已停止点击")
        return x, y

    # ---------------- 视频列表与上传 ----------------

    _ITEMS_JS = f"""
    (() => {{
      const re = /(\\S.*?\\.{_VIDEO_EXT_RE})/i;
      return [...document.querySelectorAll('.batchItemWrap')].map(el => {{
        const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
        const titleEl = el.querySelector('.batchItemTitle');
        let filename = titleEl ? (titleEl.innerText || '').trim() : '';
        if (!filename) {{
          const m = text.match(re);
          filename = m ? m[1] : '';
        }}
        return {{
          filename,
          text,
          uploaded: text.includes('已上传'),
          failed: text.includes('上传失败'),
          active: /batchItemWrap-active/.test(el.className || ''),
        }};
      }});
    }})()
    """

    def get_items(self) -> list[dict]:
        return self._eval_frame(self._ITEMS_JS) or []

    def _items_if_ready(self) -> list[dict] | None:
        """iframe 编辑界面就绪时返回条目列表，否则返回 None（不阻塞等待）。"""
        if self._try_iframe_context() is None:
            return None
        try:
            return self._eval_frame(self._ITEMS_JS) or []
        except PageError:
            return None

    @staticmethod
    def _item_locator(filename: str) -> str:
        """按完整文件名选中条目，防止 1.mp4 误匹配到 11.mp4。"""
        return f"""[...document.querySelectorAll('.batchItemWrap')].find(n => {{
            const title = n.querySelector('.batchItemTitle')?.innerText.trim();
            if (title) return title === {json.dumps(filename)};
            return (n.innerText || '').split(/\\r?\\n/).some(line => line.trim() === {json.dumps(filename)});
        }})"""

    def _upload_failure_reason(self, filename: str | None = None) -> str:
        """点击失败条目的「查看原因」，读取页面弹出的失败原因文本（读不到返回空串）。"""
        try:
            selector = (
                self._item_locator(filename)
                if filename
                else "[...document.querySelectorAll('.batchItemWrap')].find(n => (n.innerText || '').includes('上传失败'))"
            )
            locator = f"""(() => {{
              const it = {selector};
              return it && [...it.querySelectorAll('*')].find(n => (n.innerText || '').trim() === '查看原因');
            }})()"""
            self._click(*self._frame_click_point(locator))
            interaction.pause(0.7)
            raw = self._eval_frame("""
            (() => {
              const texts = [];
              for (const el of document.querySelectorAll('.next-message, [class*="message"], [class*="dialog"], [class*="popup"], [class*="tooltip"], [role="tooltip"], [role="dialog"]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                if (t && t.indexOf('上传失败') >= 0 && t.length < 300) texts.push(t);
              }
              if (!texts.length) {
                const body = document.body.innerText || '';
                for (const line of body.split('\\n')) {
                  const t = line.trim();
                  if (t.indexOf('上传失败') >= 0 && t.length > 6 && t.length < 300) texts.push(t);
                }
              }
              return texts[0] || '';
            })()
            """) or ""
            # 用真实鼠标点「我知道了」关闭原因弹窗（JS click 在 Next 弹窗上不一定生效，弹窗不关会挡住后续删除/填写）
            try:
                dialog = "[...document.querySelectorAll('.next-dialog')].find(d => (d.innerText || '').includes('上传失败'))"
                if self._eval_frame(f"!!({dialog})"):
                    btn_loc = (
                        "[...(" + dialog + ").querySelectorAll('button, [role=\"button\"], div, span, a')]"
                        ".filter(n => (n.innerText || '').trim() === '我知道了')"
                        ".sort((a, b) => a.querySelectorAll('*').length - b.querySelectorAll('*').length)[0]"
                    )
                    clicked_close = False
                    if self._eval_frame(f"!!({btn_loc})"):
                        x, y = self._frame_click_point(btn_loc)
                        self._click(x, y)
                        clicked_close = True
                    if not clicked_close:
                        close_loc = "(" + dialog + ").querySelector('.next-dialog-close')"
                        if self._eval_frame(f"!!({close_loc})"):
                            x, y = self._frame_click_point(close_loc)
                            self._click(x, y)
                    if not self._wait_frame_until(f"!({dialog})", timeout=2.5):
                        self.page.keyboard.press("Escape")
                        self._wait_frame_until(f"!({dialog})", timeout=1.5)
            except PageError:
                pass
            interaction.pause(0.25)
            text = str(raw).strip()
            if text.startswith("上传失败"):
                text = text[len("上传失败"):].strip()
            if text.endswith("我知道了"):
                text = text[: -len("我知道了")].strip()
            return text[:160]
        except PageError:
            return ""

    def _remove_failed_item(self, filename: str, timeout: float = 10.0) -> None:
        """从批量发布列表删除一个上传失败的视频条目（点删除图标 → 确认）。"""
        icon_loc = (
            self._item_locator(filename)
            + "?.querySelector('.batchItemTop i.next-icon')"
        )
        if not self._eval_frame(f"!!({icon_loc})"):
            raise PageError(f"列表里找不到上传失败的视频条目：{filename}")
        x, y = self._frame_click_point(icon_loc)
        self._click(x, y)
        dlg = "[...document.querySelectorAll('.next-dialog')].find(d => (d.innerText || '').includes('确认删除视频'))"
        if not self._wait_frame_until(f"!!({dlg})", timeout=5.0):
            raise PageError("删除视频条目的确认弹窗没有出现")
        ok_loc = (
            "[...(" + dlg + ").querySelectorAll('button')]"
            ".find(function (b) { var t = (b.innerText || '').trim(); return t === '确认' || t === '确定'; })"
        )
        x, y = self._frame_click_point(ok_loc)
        self._click(x, y)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            items = self._items_if_ready()
            if items is not None and all(filename != it.get("filename") for it in items):
                return
            interaction.pause(0.35)
        raise PageError(f"删除上传失败视频条目超时：{filename}")

    def _add_video(self, path, *, append):
        if not self.page.url.startswith("https://creator.guanghe.taobao.com/"):
            raise PageError("光合页面已跳转，停止上传")
        # 光合会预加载隐藏的编辑器，首条必须由外层页面接收，再由弹窗追加。
        if not append and self._top_state() == "landing":
            target = self.page.locator(".next-upload-dragable input[type=file]")
        else:
            frame = self._try_iframe_context()
            if not frame or not frame.frame_element().is_visible():
                raise PageError("未找到可见的批量上传表单")
            target = frame.locator(".next-upload-inner input[type=file], input[type=file][multiple]")
        target.first.set_input_files(path, timeout=60000)

    @staticmethod
    def _check_uploaded(items: list[dict], uploaded: dict[str, str]) -> None:
        names = [it["filename"] for it in items]
        if (len(names) != len(uploaded) or set(names) != set(uploaded)
                or any(not it["uploaded"] or it.get("failed") for it in items)):
            raise PageError("页面上传列表与本批已完成清单不一致，已停止本批，避免重复或遗漏")

    def upload_videos(self, paths: list[str], timeout: float = 900.0, cancelled=None,
                      on_start=None, on_failed=None) -> UploadOutcome:
        """逐条上传。只有上一条出现明确成功或失败结果，才允许添加下一条。"""
        if not paths:
            raise PageError("没有要上传的视频")
        if len({Path(path).name.casefold() for path in paths}) != len(paths):
            raise PageError("本批存在同名视频，无法逐条核对")
        outcome = UploadOutcome()

        def check_cancel():
            if cancelled and cancelled():
                raise PageError("用户取消")

        for index, path in enumerate(paths, 1):
            check_cancel()
            name = Path(path).name
            existing = self._items_if_ready()
            if index == 1 and existing:
                raise PageError("批量发布页存在草稿，请先清空视频列表后再运行")
            if index > 1:
                self._check_uploaded(existing or [], outcome.uploaded)
            if on_start:
                on_start(index, name)
            check_cancel()
            # 落地页的上传区有时在弹窗下依然存在，追加时优先使用已打开的弹窗。
            self._add_video(path, append=index > 1 and existing is not None)
            deadline = time.monotonic() + timeout
            while True:
                check_cancel()
                if time.monotonic() >= deadline:
                    raise PageError(f"等待 {name} 上传完成超时（{timeout:g} 秒），未继续添加视频")
                items = self._items_if_ready()
                if items is not None:
                    current = [it for it in items if it["filename"] == name]
                    if len(current) > 1:
                        raise PageError(f"页面上出现多个同名视频 {name}，已停止本批")
                    if current and current[0].get("failed"):
                        reason = self._upload_failure_reason(name) or "页面提示上传失败"
                        outcome.failed.append({"filename": name, "reason": reason})
                        if on_failed:
                            on_failed(name, reason)
                        check_cancel()
                        self._remove_failed_item(name)
                        break
                    if current and current[0]["uploaded"]:
                        outcome.uploaded[name] = current[0].get("text", "")
                        self._check_uploaded(items, outcome.uploaded)
                        break
                interaction.pause(0.5)
        if outcome.uploaded:
            self._check_uploaded(self._items_if_ready() or [], outcome.uploaded)
        return outcome

    # ---------------- 表单填写 ----------------

    def _click_video_item(self, filename: str, fy: float = 0.2) -> None:
        """用真实鼠标点击左侧视频条目。

        使用鼠标事件：JS 的 el.click() 不会让正在输入的标题框失焦，
        导致上一条视频的编辑没提交、切换后表单脏数据。
        """
        locator = self._item_locator(filename)
        if not self._eval_frame(f"!!({locator})"):
            raise PageError(f"批量发布列表里找不到视频：{filename}")
        x, y = self._frame_click_point(locator, fy=fy)
        self._click(x, y)

    def select_video(self, filename: str, timeout: float = 12.0) -> None:
        """点击左侧视频条目并等表单切到该视频（填写前用，要求该视频尚未填写）。

        预览区在视频未填写时显示「文件名（不带扩展名）」；填写后显示的是文案而不是标题，
        所以已填写视频的切换确认由 verify_video 直接比对表单内容完成。
        """
        stem = filename.rsplit(".", 1)[0]
        self._click_video_item(filename)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self._eval_frame(f"""
            (() => {{
              const active = document.querySelector('.batchItemWrap-active');
              const info = document.querySelector('[class*="video-show--info--"]');
              const titleEl = document.querySelector('input[placeholder="{_TITLE_PLACEHOLDER}"]');
              return {{
                active: !!active && active === ({self._item_locator(filename)}),
                preview: info ? info.innerText.trim() : '',
                title: titleEl ? titleEl.value : '',
              }};
            }})()
            """)
            if state and state.get("active"):
                preview = (state.get("preview") or "").strip()
                # 未填写视频的预览区显示文件名（不含扩展名）；标题框可能残留上一条内容（页面不回填空值），
                # 不把标题为空当切换完成条件，随后 fill_title 会全选覆盖；切换后再稍等表单状态稳定。
                if stem in preview:
                    interaction.pause(0.35)
                    return
            interaction.pause(0.25)
        raise PageError(f"切换到视频 {filename} 后表单内容没有更新")

    def _read_title(self) -> str:
        return self._eval_frame("""
        (() => {
          const el = document.querySelector('input[placeholder="%s"]');
          return el ? el.value : null;
        })()
        """ % _TITLE_PLACEHOLDER)

    def fill_title(self, text: str) -> None:
        x, y = self._frame_click_point(f"document.querySelector('input[placeholder=\"{_TITLE_PLACEHOLDER}\"]')")
        self._click(x, y)
        interaction.pause(0.15)
        self.page.keyboard.press("ControlOrMeta+a")
        self.page.keyboard.press("Backspace")
        self.page.keyboard.insert_text(text)
        interaction.pause(0.25)
        if self._read_title() == text:
            return
        # 兜底：走原生 setter + input 事件（React 受控输入）
        self._eval_frame("""
        (() => {
          const el = document.querySelector('input[placeholder="%s"]');
          if (!el) return false;
          const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
          setter.call(el, %s);
          el.dispatchEvent(new Event('input', { bubbles: true }));
          return true;
        })()
        """ % (_TITLE_PLACEHOLDER, json.dumps(text)))
        interaction.pause(0.3)
        got = self._read_title()
        if got != text:
            raise PageError(f"标题写入失败：期望「{text}」，页面实际「{got}」")

    def _read_body(self) -> str:
        return (self._eval_frame("""
        (() => {
          const el = document.querySelector('.rich-text-content');
          return el ? (el.innerText || '') : null;
        })()
        """) or "").strip()

    # 语雀 Cangjie 编辑器的输入载体是挂在文档里的隐藏 textarea（带 data-cangjie-dockey）
    _EDITOR_FOCUSED_JS = (
        "(() => { const a = document.activeElement;"
        " return !!(a && a.tagName === 'TEXTAREA' && a.hasAttribute('data-cangjie-dockey')); })()"
    )

    def _editor_focused(self) -> bool:
        return bool(self._eval_frame(self._EDITOR_FOCUSED_JS))

    def _body_counter(self) -> str:
        return (self._eval_frame(
            "(() => { const el = document.querySelector('.richText-text-limit');"
            " return el ? el.innerText.trim() : ''; })()"
        ) or "")

    def fill_body(self, text: str) -> None:
        # 进入编辑态：若焦点不在编辑器，点正文可编辑文字行（点大块容器中心可能落在空白处不聚焦）
        editor_locator = (
            "document.querySelector('.rich-text-content [data-cangjie-editable=\"true\"]')"
            " || document.querySelector('.rich-text-content')"
        )
        for _ in range(3):
            if self._editor_focused():
                break
            x, y = self._frame_click_point(editor_locator)
            self._click(x, y)
            interaction.pause(0.35)
        if not self._editor_focused():
            raise PageError("没能让文案编辑器进入输入状态（点击后焦点不在编辑器）")
        self.page.keyboard.press("ControlOrMeta+a")
        self.page.keyboard.press("Backspace")
        interaction.pause(0.15)
        self.page.keyboard.insert_text(text)
        # 等编辑器把内容同步进页面状态（字数计数 = len(text)），否则切换视频会丢内容
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if self._body_matches(text) and self._body_counter().startswith(f"{len(text)}/"):
                interaction.pause(0.25)
                return
            interaction.pause(0.25)
        # 兜底：通过编辑器可编辑区执行命令
        self._eval_frame("""
        (() => {
          const el = document.querySelector('.rich-text-content [data-cangjie-editable="true"], .rich-text-content');
          if (!el) return false;
          el.focus();
          document.execCommand('selectAll');
          document.execCommand('delete');
          document.execCommand('insertText', false, %s);
          return true;
        })()
        """ % json.dumps(text))
        interaction.pause(0.4)
        if not (self._body_matches(text) and self._body_counter().startswith(f"{len(text)}/")):
            got = self._read_body()
            raise PageError(f"文案写入失败：期望「{text[:20]}…」，页面实际「{got[:20]}…」")

    def _body_matches(self, text: str) -> bool:
        got = self._read_body()
        norm = lambda s: (s or "").replace("\r\n", "\n").strip()
        return norm(got) == norm(text)

    def read_form(self) -> dict:
        return {"title": self._read_title() or "", "body": self._read_body() or ""}

    _COVER_STATE_JS = r"""
    (() => {
      const active = document.querySelectorAll('.batchItemWrap-active');
      if (active.length !== 1 || active[0] !== (__EXPECTED_ITEM__)) return {reason:'当前视频不匹配'};
      const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
        && !el.closest('[hidden],[aria-hidden="true"]');
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      const labels = [];
      for (let n; (n = walker.nextNode());) {
        const text = n.data.trim();
        if (text && visible(n.parentElement)) labels.push({text, el:n.parentElement});
      }
      const start = labels.findIndex(x => x.text === '视频封面');
      const end = labels.findIndex((x,i) => i > start && x.text === '视频描述');
      if (start < 0 || end < 0) return {reason:'未找到视频封面区域'};
      const area = labels.slice(start + 1, end);
      const text = area.map(x => x.text).join('').replace(/\s/g, '');
      if (/生成失败|生成出错|无法生成/.test(text)) return {reason:'智能封面生成失败', failed:true};
      if (/生成中|请耐心等待/.test(text)) return {reason:'智能封面生成中'};
      const heading = area.findIndex(x => x.text === '智能封面图');
      if (heading < 0) return {reason:'未找到智能封面图'};
      const badges = area.slice(0, heading).filter(x => x.text === '智能封面');
      const undo = area.slice(heading + 1).filter(x => x.text === '撤销使用');
      if (badges.length !== 1 || undo.length !== 1) return {reason:'未确认唯一已应用的智能封面'};

      // 分别从主图角标和“撤销使用”查找对应图片，避免把相邻候选图当作已选图。
      function imageFor(marker) {
        for (let el = marker; el && !el.contains(area[heading].el); el = el.parentElement) {
          const images = [...el.querySelectorAll('img')].filter(img =>
            visible(img) && img.width >= 40 && img.height >= 40);
          if (!images.length) continue;
          const img = images[0];
          if (images.length !== 1 || !img.complete || !img.naturalWidth || !img.naturalHeight) return null;
          return img.currentSrc || img.src;
        }
        return null;
      }
      const preview = imageFor(badges[0].el);
      const selected = imageFor(undo[0].el);
      if (!preview || !selected) return {reason:'主封面或选中图片未加载'};
      return {ready:true, preview, selected};
    })()
    """

    def wait_cover_ready(self, filename: str, timeout: float = COVER_READY_TIMEOUT, cancelled=None) -> float:
        """连续两次读到当前视频的同一组已应用封面状态才放行。"""
        expression = self._COVER_STATE_JS.replace('__EXPECTED_ITEM__', self._item_locator(filename))
        previous = None
        reason = '未读取到封面状态'
        start = time.monotonic()
        deadline = start + timeout
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise PageError("用户取消")
            try:
                state = self._eval_frame(expression) or {}
            except PageError:
                state = {'reason': '发布表单暂不可读'}
            reason = state.get('reason', '等待封面状态稳定')
            if state.get('failed'):
                raise PageError(f"{filename}：{reason}，已停止提交")
            if state.get('ready') and previous == state:
                return time.monotonic() - start
            previous = state
            interaction.pause(0.5)
        raise PageError(f"{filename}：智能封面校验超时（{timeout:g} 秒），{reason}，已停止提交")

    def verify_video(self, filename: str, title: str, body: str, timeout: float = 12.0) -> None:
        """切到该视频并回读表单，确认标题/文案已经真正保存到该视频上。"""
        self._click_video_item(filename)
        norm = lambda s: (s or "").replace("\r\n", "\n").strip()
        deadline = time.monotonic() + timeout
        next_reclick = time.monotonic() + 3.0
        got_title = got_body = ""
        while time.monotonic() < deadline:
            state = self._eval_frame(f"""
            (() => {{
              const active = document.querySelector('.batchItemWrap-active');
              const titleEl = document.querySelector('input[placeholder="{_TITLE_PLACEHOLDER}"]');
              const bodyEl = document.querySelector('.rich-text-content');
              return {{
                active: !!active && active === ({self._item_locator(filename)}),
                title: titleEl ? titleEl.value : '',
                body: bodyEl ? (bodyEl.innerText || '') : '',
              }};
            }})()
            """)
            if state:
                got_title, got_body = state.get("title") or "", state.get("body") or ""
                if state.get("active") and norm(got_title) == norm(title) and norm(got_body) == norm(body):
                    return
            if time.monotonic() >= next_reclick:
                # 页面偶发切换后标题框未及时刷新的情况：再点一次该视频条目让表单重新加载
                try:
                    self._click_video_item(filename)
                except PageError:
                    pass
                next_reclick = time.monotonic() + 3.0
            interaction.pause(0.3)
        raise PageError(
            f"回读校验不一致：{filename} 标题实际「{got_title[:24]}」/文案实际「{got_body[:24]}…」"
        )

    def read_declaration(self) -> str:
        """当前视频已勾选的创作者声明（未选返回空串）。创作者声明是按视频单独保存的。"""
        return (self._eval_frame("""
        (() => {
          const wrap = document.querySelector('[class*="publish-button--claim--"]');
          if (!wrap) return '';
          const checked = [...wrap.querySelectorAll('label.next-radio-wrapper')].find(l => {
            const i = l.querySelector('input[type="radio"]');
            return i && (i.checked || i.getAttribute('aria-checked') === 'true');
          });
          return checked ? (checked.innerText || '').trim() : '';
        })()
        """) or "").strip()

    def choose_declaration(self, label: str) -> None:
        if label not in DECLARATION_OPTIONS:
            raise PageError(f"不支持的创作者声明：{label}")
        locator = f"""(() => {{
          const wrap = document.querySelector('[class*="publish-button--claim--"]') || document;
          return [...wrap.querySelectorAll('label.next-radio-wrapper')].find(l =>
            l.querySelector('.next-radio-label')?.innerText.trim() === {json.dumps(label)});
        }})()"""
        if self.read_declaration() == label:
            return
        self._click(*self._frame_click_point(f"({locator}).querySelector('.next-radio-label')"))
        # 等 React 状态更新后再确认
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if self.read_declaration() == label:
                return
            interaction.pause(0.2)
        got = self.read_declaration()
        raise PageError(f"选择创作者声明失败：期望「{label}」，页面实际「{got or '未选中'}」")

    # ---------------- 关联商品 ----------------

    @staticmethod
    def _dialog_js(title: str) -> str:
        """返回在 iframe 内定位指定标题的 .next-dialog 的 JS 表达式。"""
        return (
            "[...document.querySelectorAll('.next-dialog')].find(function (d) {"
            " var h = d.querySelector('.next-dialog-header');"
            " return h && (h.innerText || '').trim() === " + json.dumps(title) + "; })"
        )

    @staticmethod
    def _norm_text(text: str) -> str:
        return re.sub(r"\s+", "", text or "").lower()

    @staticmethod
    def _id_from_href(href: str) -> str:
        m = re.search(r"[?&]id=(\d+)", href or "")
        return m.group(1) if m else ""

    def _wait_frame_until(self, js: str, timeout: float = 10.0, interval: float = 0.25) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self._eval_frame(js):
                    return True
            except PageError:
                pass
            interaction.pause(interval)
        return False

    def _close_dialog(self, title: str) -> None:
        dlg = self._dialog_js(title)
        try:
            locator = f"""(() => {{
              const d = {dlg};
              if (!d) return null;
              return [...d.querySelectorAll('button')].find(b => (b.innerText || '').trim() === '取消')
                  || d.querySelector('.next-dialog-close');
            }})()"""
            self._click(*self._frame_click_point(locator))
        except PageError:
            pass
        self._wait_frame_until(f"!({dlg})", timeout=4.0)

    def read_attached_products(self) -> list[str]:
        """当前视频已关联的商品 id 列表（页面「关联商品」区域里 data-id）。"""
        res = self._eval_frame("""
        (() => {
          const box = document.querySelector('[class*="publish-content__item-v2--item-container--"]');
          if (!box) return [];
          return [...box.querySelectorAll('[data-id]')].map(n => n.getAttribute('data-id')).filter(Boolean);
        })()
        """)
        return [str(x) for x in (res or [])]

    def _product_search_once(
        self, dialog: str, keyword: str, product_id: str, product_name: str, timeout: float = 8.0
    ) -> tuple[bool, str]:
        """在已打开的关联商品弹层里搜索一次关键词，返回 (是否匹配到目标商品, 匹配到的商品 id)。"""
        input_loc = f"({dialog} || document).querySelector('input[placeholder=\"输入商品关键词或商品ID\"]')"
        if not self._eval_frame(f"!!({input_loc})"):
            raise PageError("关联商品弹层里找不到搜索输入框")
        x, y = self._frame_click_point(input_loc)
        self._click(x, y)
        interaction.pause(0.15)
        self.page.keyboard.press("ControlOrMeta+a")
        self.page.keyboard.press("Backspace")
        self.page.keyboard.insert_text(keyword)
        interaction.pause(0.2)
        self.page.keyboard.press("Enter")
        deadline = time.monotonic() + timeout
        stale_since: float | None = None
        while time.monotonic() < deadline:
            raw = self._eval_frame(f"""
            (() => {{
              const d = {dialog};
              if (!d) return JSON.stringify({{ cards: [], notfound: false }});
              const cards = [...d.querySelectorAll('[class*="publish-content__item-v2--itemCard--"]')].map((c) => {{
                const a = c.querySelector('a[href]');
                return {{
                  text: (c.innerText || '').replace(/\\s+/g, ' ').trim(),
                  href: a ? (a.getAttribute('href') || '') : '',
                }};
              }});
              return JSON.stringify({{
                cards: cards,
                notfound: (d.innerText || '').indexOf('没有找到') >= 0,
              }});
            }})()
            """)
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                data = {}
            cards = data.get("cards") or []
            for card in cards:
                href = card.get("href", "") or ""
                href_id = self._id_from_href(href)
                if product_id and href_id == product_id:
                    return True, product_id
            if data.get("notfound"):
                return False, ""
            if cards:
                # 列表里还是旧内容（如默认的“已购商品”），最多再等 5 秒看搜索结果是否刷新
                if stale_since is None:
                    stale_since = time.monotonic()
                elif time.monotonic() - stale_since > 5.0:
                    return False, ""
            interaction.pause(0.4)
        return False, ""

    def attach_product(self, product_id: str, product_name: str = "", product_link: str = "") -> str:
        """给当前视频关联商品（严格模式：搜不到就抛错）。

        在「关联商品」弹层按 商品ID → 商品名称 依次搜索，按结果卡片链接里的商品 id
        精确匹配，勾选后点「确定」，并回读「已关联商品」区域确认 data-id 已出现。
        """
        if product_id and product_id in self.read_attached_products():
            return product_id
        trigger = (
            "document.querySelector('[class*=\"publish-content__item-v2--item-container--\"]')"
            ".querySelector('[class*=\"publish-content__item-v2--item-trigger-text--\"]')"
        )
        x, y = self._frame_click_point(trigger)
        self._click(x, y)
        dialog = self._dialog_js("关联商品")
        if not self._wait_frame_until(f"!!({dialog})", timeout=8.0):
            raise PageError("关联商品弹层没有打开")
        if not self._wait_frame_until(
            f"!!(({dialog}).querySelector('input[placeholder=\"输入商品关键词或商品ID\"]'))", timeout=8.0
        ):
            self._close_dialog("关联商品")
            raise PageError("关联商品弹层里找不到搜索输入框")
        try:
            keywords: list[str] = []
            for kw in (product_id, product_name):
                kw = (kw or "").strip()
                if kw and kw not in keywords:
                    keywords.append(kw)
            chosen_id = ""
            found_match = False
            for keyword in keywords:
                found, got_id = self._product_search_once(dialog, keyword, product_id, product_name)
                if found:
                    found_match = True
                    chosen_id = got_id
                    break
            if not found_match:
                raise PageError(
                    "关联商品失败：在淘宝可选商品里搜不到「"
                    + (product_name or product_id or product_link or "未知商品") + "」"
                )
            tagged = self._eval_frame(f"""
            (() => {{
              const d = {dialog};
              if (!d) return false;
              const cards = [...d.querySelectorAll('[class*="publish-content__item-v2--itemCard--"]')];
              for (const c of cards) {{
                const a = c.querySelector('a[href]');
                const m = a ? (a.getAttribute('href') || '').match(/[?&]id=(\\d+)/) : null;
                if (m && {json.dumps(chosen_id)} && m[1] === {json.dumps(chosen_id)}) {{
                  c.setAttribute('data-qf-pick', '1');
                  return true;
                }}
              }}
              return false;
            }})()
            """)
            if not tagged:
                raise PageError("关联商品失败：搜索结果里没能定位到目标商品卡片")
            cb_loc = (
                "document.querySelector('[data-qf-pick=\"1\"] label[class*=\"checkboxWrapper\"]')"
                " || document.querySelector('[data-qf-pick=\"1\"] label')"
            )
            x, y = self._frame_click_point(cb_loc)
            self._click(x, y)
            interaction.pause(0.3)
            checked_js = (
                "(() => { const i = document.querySelector('[data-qf-pick=\"1\"] input[type=checkbox]');"
                " return !!(i && i.checked); })()"
            )
            if not self._wait_frame_until(checked_js, timeout=2.5):
                self._click(*self._frame_click_point(cb_loc))
                if not self._wait_frame_until(checked_js, timeout=2.0):
                    raise PageError("关联商品失败：没能勾选目标商品")
            ok_loc = (
                "[...(" + dialog + ").querySelectorAll('button')]"
                ".find(function (b) { return (b.innerText || '').trim() === '确定'; })"
            )
            x, y = self._frame_click_point(ok_loc)
            self._click(x, y)
            if not self._wait_frame_until(f"!({dialog})", timeout=6.0):
                raise PageError("关联商品弹层点击确定后没有关闭")
            deadline = time.monotonic() + 5.0
            ids: list[str] = []
            while time.monotonic() < deadline:
                ids = self.read_attached_products()
                if chosen_id and ids == [chosen_id]:
                    return chosen_id
                interaction.pause(0.3)
            raise PageError(
                "关联商品失败：确定后「已关联商品」里没有出现目标商品"
                f"（期望 {chosen_id or product_name or '?'}，实际 {'、'.join(ids) or '无'}）"
            )
        finally:
            try:
                still_open = self._eval_frame(f"!!({dialog})")
            except PageError:
                still_open = False
            if still_open:
                self._close_dialog("关联商品")

    # ---------------- 参与话题活动 ----------------

    def read_topic_activity(self) -> str:
        """当前视频已参与的话题活动名称（未参与返回空串）。"""
        res = self._eval_frame("""
        (() => {
          const el = document.querySelector('.topic-v2-root [class*="publish-content__topic-v2--topic-title-font--"]');
          return el ? (el.innerText || '').trim() : '';
        })()
        """)
        return (res or "").strip()

    def _topic_search(self, dialog: str, keyword: str, timeout: float = 9.0) -> list[dict]:
        """在话题选择弹层里搜索关键词，返回结果卡片 [{idx, title}]；没搜到返回 []。"""
        input_loc = f"({dialog} || document).querySelector('input[placeholder=\"输入关键词搜索\"]')"
        if not self._eval_frame(f"!!({input_loc})"):
            raise PageError("话题选择弹层里找不到搜索输入框")
        x, y = self._frame_click_point(input_loc)
        self._click(x, y)
        interaction.pause(0.15)
        self.page.keyboard.press("ControlOrMeta+a")
        self.page.keyboard.press("Backspace")
        self.page.keyboard.insert_text(keyword)
        interaction.pause(0.2)
        self.page.keyboard.press("Enter")
        interaction.pause(1.5)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._eval_frame(f"""
            (() => {{
              const d = {dialog};
              if (!d) return JSON.stringify({{ cards: [], notfound: false }});
              const cards = [...d.querySelectorAll('[class*="publish-content__topic-v2--topic-card--"]')].map((c, i) => {{
                const t = c.querySelector('[class*="publish-content__topic-v2--topic-title-font--"]');
                return {{ idx: i, title: t ? (t.innerText || '').trim() : '' }};
              }}).filter(c => c.title);
              return JSON.stringify({{
                cards: cards,
                notfound: (d.innerText || '').indexOf('没有找到相关话题') >= 0,
              }});
            }})()
            """)
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                data = {}
            cards = data.get("cards") or []
            if cards:
                return cards
            if data.get("notfound"):
                return []
            interaction.pause(0.4)
        return []

    def join_topic_activity(self, keywords) -> str:
        """仅选择完整名称匹配的官方活动，禁止从模糊结果中轮选。"""
        kws = [k.strip() for k in (keywords or ()) if k and k.strip()]
        if not kws:
            raise PageError("未指定话题活动")
        trigger = "document.querySelector('.topic-v2-root [class*=\"publish-content__topic-v2--select_right--\"]')"
        if not self._eval_frame(f"!!({trigger})"):
            # 已选过话题时入口显示为“替换”
            trigger = (
                "[...document.querySelectorAll('.topic-v2-root .area-options-btn-text')]"
                ".find(n => (n.innerText || '').trim() === '替换')"
            )
        if not self._eval_frame(f"!!({trigger})"):
            raise PageError("找不到参与话题活动的入口")
        x, y = self._frame_click_point(trigger)
        self._click(x, y)
        dialog = self._dialog_js("话题选择")
        if not self._wait_frame_until(f"!!({dialog})", timeout=8.0):
            raise PageError("话题选择弹层没有打开")
        if not self._wait_frame_until(
            f"!!(({dialog}).querySelector('input[placeholder=\"输入关键词搜索\"]'))", timeout=8.0
        ):
            self._close_dialog("话题选择")
            raise PageError("话题选择弹层里找不到搜索输入框")
        try:
            for keyword in kws:
                cards = self._topic_search(dialog, keyword)
                if not cards:
                    continue
                matches = [c for c in cards if c["title"].strip().lstrip("#＃").strip() == keyword]
                if len(matches) != 1:
                    continue
                pick = matches[0]
                card_loc = (
                    "[...(" + dialog + ").querySelectorAll('[class*=\"publish-content__topic-v2--topic-card--\"]')]"
                    "[" + str(int(pick["idx"])) + "]"
                )
                x, y = self._frame_click_point(card_loc, fy=0.4)
                self._click(x, y)
                active_js = rf"""
                (() => {{
                  const d = {dialog};
                  if (!d) return false;
                  const card = d.querySelectorAll('[class*="publish-content__topic-v2--topic-card--"]')[{int(pick["idx"])}];
                  if (!card) return false;
                  const title = card.querySelector('[class*="topic-title-font--"]')?.innerText.trim();
                  if (title !== {json.dumps(pick["title"])}) return false;
                  const summary = (d.innerText || '').split('当前选中话题');
                  if (summary.length === 2) {{
                    const selected = summary[1].replace(/^[\s：:#＃]+/, '').split(/\n|确认提交/)[0].trim();
                    return selected === {json.dumps(keyword)};
                  }}
                  return !!card.querySelector('[class*="topic-card-select-active"]');
                }})()
                """
                if not self._wait_frame_until(active_js, timeout=2.5):
                    retry_loc = f"""(({card_loc})?.querySelector('[class*="topic-card-select"]') || ({card_loc}))"""
                    self._click(*self._frame_click_point(retry_loc))
                    if not self._wait_frame_until(active_js, timeout=2.0):
                        raise PageError(f"话题活动选中失败：{pick['title']}")
                ok_loc = (
                    "[...(" + dialog + ").querySelectorAll('button')]"
                    ".find(function (b) { return (b.innerText || '').trim() === '确认提交'; })"
                )
                x, y = self._frame_click_point(ok_loc)
                self._click(x, y)
                if not self._wait_frame_until(f"!({dialog})", timeout=6.0):
                    raise PageError("话题选择弹层点击确认提交后没有关闭")
                want = self._norm_text(pick["title"])
                deadline = time.monotonic() + 4.0
                got = ""
                while time.monotonic() < deadline:
                    got = self.read_topic_activity()
                    if self._norm_text(got) == want:
                        return pick["title"]
                    interaction.pause(0.25)
                raise PageError(f"话题活动校验失败：期望「{pick['title']}」，页面实际「{got or '未参与'}」")
            raise PageError("未找到唯一匹配的官方话题活动")
        finally:
            try:
                still_open = self._eval_frame(f"!!({dialog})")
            except PageError:
                still_open = False
            if still_open:
                self._close_dialog("话题选择")

    # ---------------- 提交与结果 ----------------

    def click_publish(self, filename: str, before_submit=None) -> None:
        # 提交前再确认一次当前视频的智能封面已经生成完
        self.wait_cover_ready(filename)
        locator = """[...document.querySelectorAll('button')].find(b =>
            (b.innerText || '').trim() === '批量发布' && b.getClientRects().length && !b.disabled)"""
        # 仅在本批准备提交时开始收集发布响应。
        self.page.on("response", self._record_response)
        point = self._frame_click_point(locator)
        interaction.check_cancel()
        if before_submit:
            before_submit()
        self._click(*point)

    _SUCCESS_RE = re.compile(r"(\d+)\s*条\s*内容发布成功")
    _FAIL_RE = re.compile(r"(\d+)\s*条\s*内容发布失败")
    _PROBLEM_MARKERS = ("视频信息校验失败", "暂无待发布内容", "请确认全部视频文件上传成功", "请等待视频加载完成", "正在发布中")

    def wait_publish_result(self, timeout: float = 240.0, cancelled=None) -> PublishOutcome:
        """等待批量发布结果提示，解析「N条内容发布成功/失败」数量与错误提示，
        同时收集 publish 接口返回的逐条视频 id（写入 PublishOutcome.published）。"""
        deadline = time.monotonic() + timeout
        outcome = PublishOutcome()
        seen_markers: set[str] = set()
        first_seen_at: float | None = None
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise PageError("用户取消")
            if first_seen_at is not None and time.monotonic() >= first_seen_at + 8:
                outcome.published = list(self.published)
                return outcome
            try:
                text = self._eval_frame("""(() => {
                  // 结果提示可能拆在多个文本节点内，忽略表单文案和隐藏模板。
                  const skip = '.rich-text-content, .batchItemWrap, textarea, input, [class*="video-show--info--"], script, style';
                  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                  const parts = [];
                  while (walker.nextNode()) {
                    const el = walker.currentNode.parentElement;
                    if (el && !el.closest(skip) && el.getClientRects().length) parts.push(walker.currentNode.data);
                  }
                  return parts.join(' ');
                })()""")
            except PageError:
                interaction.pause(0.3)
                continue
            m_ok = self._SUCCESS_RE.search(text)
            m_fail = self._FAIL_RE.search(text)
            if m_ok:
                outcome.success_count = max(outcome.success_count, int(m_ok.group(1)))
            if m_fail:
                outcome.fail_count = max(outcome.fail_count, int(m_fail.group(1)))
            for marker in self._PROBLEM_MARKERS:
                if marker in text and marker not in seen_markers:
                    seen_markers.add(marker)
                    if marker != "正在发布中":
                        outcome.messages.append(marker)
            if outcome.success_count or outcome.fail_count or outcome.messages:
                if first_seen_at is None:
                    first_seen_at = time.monotonic()
                # 页面成功提示有时早于最后几条响应，延迟到达的 ID 最多再收集 8 秒。
                elapsed = time.monotonic() - first_seen_at
                if elapsed >= 1.2 and (len(self.published) >= outcome.success_count or elapsed >= 8):
                    outcome.published = list(self.published)
                    return outcome
            interaction.pause(0.3)
        if first_seen_at is not None:
            outcome.published = list(self.published)
            return outcome
        raise PageError(f"等待批量发布结果超时（{timeout:.0f}s），请在光合核实")
