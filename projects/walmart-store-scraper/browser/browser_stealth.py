"""
精简版 Stealth 指纹伪装模块（不引入 playwright-stealth 依赖）
通过 add_init_script 注入 JS 伪装脚本，绕过常见的反自动化检测。

公共 API:
    apply_stealth(context_or_page, stealth_opts=None) -> (success, summary, elapsed_ms)
    random_stealth_opts() -> dict  # 从 12 组画像随机返回
    get_fingerprint_summary(page) -> dict  # 读取当前指纹

JS 注入覆盖:
    (a) navigator.webdriver 隐藏（原型链 + 自身 + Proxy）
    (b) 伪造 window.chrome（app/csi/runtime）
    (c) WebGL vendor/renderer 重写
    (d) navigator.plugins 伪造（4 插件 + MimeType + instanceof 正确）
    (e) navigator.hardwareConcurrency 设置
    (f) Function.prototype.toString 修补
    (g) 错误堆栈清理（移除 Proxy/Reflect/apply_stealth 行）
"""
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from playwright.sync_api import BrowserContext, Page

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from utils.logger import get_logger

logger = get_logger("stealth")

# ============================================================================
# 画像池：12 组预定义浏览器指纹
# ============================================================================
_FINGERPRINT_POOL = [
    {"languages": ("zh-CN", "zh", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) Iris(R) Xe Graphics", "hardware_concurrency": 8, "timezone": "Asia/Shanghai"},
    {"languages": ("zh-CN", "zh", "en"), "vendor": "NVIDIA Corporation", "renderer": "NVIDIA GeForce GTX 1650", "hardware_concurrency": 12, "timezone": "Asia/Shanghai"},
    {"languages": ("zh-CN", "zh", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) UHD Graphics 630", "hardware_concurrency": 4, "timezone": "Asia/Shanghai"},
    {"languages": ("zh-CN", "zh", "en"), "vendor": "NVIDIA Corporation", "renderer": "NVIDIA GeForce RTX 3060", "hardware_concurrency": 16, "timezone": "Asia/Shanghai"},
    {"languages": ("zh-CN", "zh", "en"), "vendor": "AMD", "renderer": "AMD Radeon Graphics", "hardware_concurrency": 8, "timezone": "Asia/Shanghai"},
    {"languages": ("en-US", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) Iris(R) Plus Graphics", "hardware_concurrency": 8, "timezone": "America/New_York"},
    {"languages": ("en-US", "en"), "vendor": "NVIDIA Corporation", "renderer": "NVIDIA GeForce MX350", "hardware_concurrency": 6, "timezone": "America/Chicago"},
    {"languages": ("en-US", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) UHD Graphics 620", "hardware_concurrency": 4, "timezone": "Europe/London"},
    {"languages": ("en-US", "en"), "vendor": "NVIDIA Corporation", "renderer": "NVIDIA GeForce RTX 2070", "hardware_concurrency": 16, "timezone": "America/Los_Angeles"},
    {"languages": ("en-US", "en"), "vendor": "Advanced Micro Devices, Inc.", "renderer": "AMD Radeon RX 580 Series", "hardware_concurrency": 8, "timezone": "Australia/Sydney"},
    {"languages": ("zh-CN", "zh", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) HD Graphics 530", "hardware_concurrency": 6, "timezone": "Asia/Shanghai"},
    {"languages": ("en-US", "en"), "vendor": "Intel Inc.", "renderer": "Intel(R) Iris(TM) Pro Graphics", "hardware_concurrency": 12, "timezone": "America/Toronto"},
]


def random_stealth_opts(site: str = "default") -> Dict[str, Any]:
    """从预定义画像池中随机返回一组配置

    Args:
        site: 站点标识。
              '1688' → 只选 zh-CN/Asia/Shanghai 画像（直连中国 IP，语言时区必须匹配）
              'walmart' 或其他 → 只选 en-US 画像（走美国代理）
              'default' → 全池随机（兼容旧调用）
    """
    pool = _FINGERPRINT_POOL
    site_lower = str(site).lower().strip()
    if site_lower == "1688":
        pool = [fp for fp in _FINGERPRINT_POOL if fp["languages"][0] == "zh-CN"]
        if not pool:
            pool = _FINGERPRINT_POOL  # 兜底
    elif site_lower in ("walmart", "default"):
        # Walmart 走美国代理，只用 en-US 画像
        _en_pool = [fp for fp in _FINGERPRINT_POOL if fp["languages"][0] == "en-US"]
        pool = _en_pool if _en_pool else _FINGERPRINT_POOL
    fp = random.choice(pool)
    return {
        "languages": tuple(fp["languages"]),
        "vendor": fp["vendor"],
        "renderer": fp["renderer"],
        "hardware_concurrency": fp["hardware_concurrency"],
        "timezone": fp["timezone"],
    }


# ============================================================================
# JS 注入脚本生成（每段独立 try/catch）
# ============================================================================
def _build_stealth_script(opts: Dict[str, Any]) -> str:
    languages = list(opts.get("languages", ("en-US", "en")))
    vendor = opts.get("vendor", "Intel Inc.")
    renderer = opts.get("renderer", "Intel(R) UHD Graphics 630")
    hw_concurrency = int(opts.get("hardware_concurrency", 8))
    webgl_override = bool(opts.get("webgl_override", False))

    return f"""
(function() {{
    const __opts = {{
        languages: {languages!r},
        vendor: {vendor!r},
        renderer: {renderer!r},
        hardwareConcurrency: {hw_concurrency},
        webglOverride: {str(webgl_override).lower()}
    }};
    const __patched = new Set();

    function __patchToString(fn, name) {{
        try {{
            Object.defineProperty(fn, 'toString', {{
                value: function() {{ return 'function ' + name + '() {{ [native code] }}'; }},
                writable: false,
                enumerable: false,
                configurable: true
            }});
            __patched.add(fn);
        }} catch(e) {{}}
    }}

    // (a) navigator.webdriver 隐藏
    try {{
        const proto = Object.getPrototypeOf(navigator);
        const descriptors = ['webdriver'];
        descriptors.forEach(function(prop) {{
            try {{
                Object.defineProperty(navigator, prop, {{
                    get: function() {{ return undefined; }},
                    configurable: true
                }});
            }} catch(e) {{}}
            try {{
                Object.defineProperty(proto, prop, {{
                    get: function() {{ return undefined; }},
                    configurable: true
                }});
            }} catch(e) {{}}
        }});
        try {{
            const origDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, 'webdriver');
            if (origDescriptor) {{
                Object.defineProperty(Navigator.prototype, 'webdriver', {{
                    get: function() {{ return undefined; }},
                    configurable: true
                }});
            }}
        }} catch(e) {{}}
        try {{
            const handler = {{
                get: function(target, prop) {{
                    if (prop === 'webdriver') return undefined;
                    const val = target[prop];
                    if (typeof val === 'function') return val.bind(target);
                    return val;
                }}
            }};
            window.navigator = new Proxy(navigator, handler);
        }} catch(e) {{}}
    }} catch(e) {{}}

    // (b) 伪造 window.chrome
    try {{
        if (!window.chrome) {{
            const chrome = {{}};
            const app = {{
                isInstalled: false,
                InstallState: {{
                    DISABLED: 'disabled',
                    INSTALLED: 'installed',
                    NOT_INSTALLED: 'not_installed'
                }},
                RunningState: {{
                    CANNOT_RUN: 'cannot_run',
                    READY_TO_RUN: 'ready_to_run',
                    RUNNING: 'running'
                }}
            }};
            const csiFn = function() {{
                const now = Date.now();
                return {{
                    onloadT: now - 1000,
                    startE: now - 1500,
                    pageT: now,
                    tran: 15,
                    ccp: 2,
                    dlg: 1,
                    rqst: 1,
                    rspd: 300,
                    mozilla: 537.36
                }};
            }};
            __patchToString(csiFn, 'csi');
            const runtime = {{
                sendMessage: function() {{}},
                onMessage: {{
                    addListener: function() {{}},
                    removeListener: function() {{}},
                    hasListener: function() {{ return false; }}
                }},
                connect: function() {{
                    return {{
                        name: '',
                        sender: {{}},
                        postMessage: function() {{}},
                        onMessage: {{ addListener: function() {{}}, removeListener: function() {{}} }},
                        onDisconnect: {{ addListener: function() {{}}, removeListener: function() {{}} }},
                        disconnect: function() {{}}
                    }};
                }},
                onConnect: {{
                    addListener: function() {{}},
                    removeListener: function() {{}},
                    hasListener: function() {{ return false; }}
                }}
            }};
            __patchToString(runtime.sendMessage, 'sendMessage');
            __patchToString(runtime.connect, 'connect');
            chrome.app = app;
            chrome.csi = csiFn;
            chrome.runtime = runtime;
            Object.defineProperty(window, 'chrome', {{
                value: chrome,
                writable: true,
                configurable: true
            }});
        }}
    }} catch(e) {{}}

    // (c) WebGL vendor/renderer 重写（仅 webglOverride=true 时启用；
    //     T1+ 有头真机必须用真实 ANGLE 串，覆写反而制造矛盾）
    if (__opts.webglOverride) {{
    try {{
        const UNMASKED_VENDOR_WEBGL = 0x9245;
        const UNMASKED_RENDERER_WEBGL = 0x9246;
        if (window.WebGLRenderingContext) {{
            const origGetParameter = WebGLRenderingContext.prototype.getParameter;
            const newGetParameter = function(pname) {{
                if (pname === UNMASKED_VENDOR_WEBGL) return __opts.vendor;
                if (pname === UNMASKED_RENDERER_WEBGL) return __opts.renderer;
                return origGetParameter.apply(this, arguments);
            }};
            __patchToString(newGetParameter, 'getParameter');
            WebGLRenderingContext.prototype.getParameter = newGetParameter;
        }}
        if (window.WebGL2RenderingContext) {{
            const origGetParameter2 = WebGL2RenderingContext.prototype.getParameter;
            const newGetParameter2 = function(pname) {{
                if (pname === UNMASKED_VENDOR_WEBGL) return __opts.vendor;
                if (pname === UNMASKED_RENDERER_WEBGL) return __opts.renderer;
                return origGetParameter2.apply(this, arguments);
            }};
            __patchToString(newGetParameter2, 'getParameter');
            WebGL2RenderingContext.prototype.getParameter = newGetParameter2;
        }}
        if (window.WebGLDebugRendererInfo) {{
            try {{
                const origGetExtension = WebGLRenderingContext.prototype.getExtension;
                const newGetExtension = function(name) {{
                    const ext = origGetExtension.apply(this, arguments);
                    if (name === 'WEBGL_debug_renderer_info' && ext) {{
                        const origGetUnmaskedVendor = ext.UNMASKED_VENDOR_WEBGL;
                        const origGetUnmaskedRenderer = ext.UNMASKED_RENDERER_WEBGL;
                        return ext;
                    }}
                    return ext;
                }};
                __patchToString(newGetExtension, 'getExtension');
                WebGLRenderingContext.prototype.getExtension = newGetExtension;
            }} catch(e) {{}}
        }}
    }} catch(e) {{}}
    }}

    // (d) navigator.plugins 伪造
    try {{
        function __makePlugin(name, description, filename, mimeTypes) {{
            const plugin = Object.create(Plugin.prototype);
            Object.defineProperty(plugin, 'name', {{ value: name, enumerable: true }});
            Object.defineProperty(plugin, 'description', {{ value: description, enumerable: true }});
            Object.defineProperty(plugin, 'filename', {{ value: filename, enumerable: true }});
            Object.defineProperty(plugin, 'length', {{ value: mimeTypes.length, enumerable: true }});
            mimeTypes.forEach(function(mt, i) {{
                Object.defineProperty(plugin, i, {{ value: mt, enumerable: true }});
                Object.defineProperty(plugin, mt.type, {{ value: mt, enumerable: true }});
            }});
            return plugin;
        }}
        function __makeMimeType(type, suffixes, description, plugin) {{
            const mt = Object.create(MimeType.prototype);
            Object.defineProperty(mt, 'type', {{ value: type, enumerable: true }});
            Object.defineProperty(mt, 'suffixes', {{ value: suffixes, enumerable: true }});
            Object.defineProperty(mt, 'description', {{ value: description, enumerable: true }});
            Object.defineProperty(mt, 'enabledPlugin', {{ value: plugin || null, enumerable: true }});
            return mt;
        }}
        function __makePluginArray(plugins) {{
            const pa = Object.create(PluginArray.prototype);
            Object.defineProperty(pa, 'length', {{ value: plugins.length, enumerable: true }});
            plugins.forEach(function(p, i) {{
                Object.defineProperty(pa, i, {{ value: p, enumerable: true }});
                Object.defineProperty(pa, p.name, {{ value: p, enumerable: true }});
            }});
            Object.defineProperty(pa, 'item', {{
                value: function(i) {{ return plugins[i] || null; }},
                enumerable: true
            }});
            Object.defineProperty(pa, 'namedItem', {{
                value: function(name) {{
                    for (let i = 0; i < plugins.length; i++) {{
                        if (plugins[i].name === name) return plugins[i];
                    }}
                    return null;
                }},
                enumerable: true
            }});
            Object.defineProperty(pa, 'refresh', {{
                value: function() {{}},
                enumerable: true
            }});
            return pa;
        }}
        function __makeMimeTypeArray(mts) {{
            const ma = Object.create(MimeTypeArray.prototype);
            Object.defineProperty(ma, 'length', {{ value: mts.length, enumerable: true }});
            mts.forEach(function(mt, i) {{
                Object.defineProperty(ma, i, {{ value: mt, enumerable: true }});
                Object.defineProperty(ma, mt.type, {{ value: mt, enumerable: true }});
            }});
            Object.defineProperty(ma, 'item', {{
                value: function(i) {{ return mts[i] || null; }},
                enumerable: true
            }});
            Object.defineProperty(ma, 'namedItem', {{
                value: function(name) {{
                    for (let i = 0; i < mts.length; i++) {{
                        if (mts[i].type === name) return mts[i];
                    }}
                    return null;
                }},
                enumerable: true
            }});
            return ma;
        }}
        const mt1 = __makeMimeType('application/pdf', 'pdf', 'Portable Document Format', null);
        const mt2 = __makeMimeType('application/x-google-chrome-pdf', 'pdf', 'Portable Document Format', null);
        const mt3 = __makeMimeType('application/x-nacl', '', 'Native Client Executable', null);
        const mt4 = __makeMimeType('application/x-pnacl', '', 'Portable Native Client Executable', null);
        const mt5 = __makeMimeType('application/x-ppapi-widevine-cdm', '', 'Widevine Content Decryption Module', null);
        const p1 = __makePlugin('Chrome PDF Plugin', 'Portable Document Format', 'internal-pdf-viewer', [mt1, mt2]);
        Object.defineProperty(mt1, 'enabledPlugin', {{ value: p1, enumerable: true }});
        Object.defineProperty(mt2, 'enabledPlugin', {{ value: p1, enumerable: true }});
        const p2 = __makePlugin('Chrome PDF Viewer', '', 'mhjfbmdgcfjbbpaeojofohoefgiehjai', [mt1]);
        const p3 = __makePlugin('Native Client', '', 'internal-nacl-plugin', [mt3, mt4]);
        Object.defineProperty(mt3, 'enabledPlugin', {{ value: p3, enumerable: true }});
        Object.defineProperty(mt4, 'enabledPlugin', {{ value: p3, enumerable: true }});
        const p4 = __makePlugin('Widevine Content Decryption Module', 'Enables Widevine licenses for playback of HTML audio/video content.', 'widevinecdmadapter.dll', [mt5]);
        Object.defineProperty(mt5, 'enabledPlugin', {{ value: p4, enumerable: true }});
        const plugins = [p1, p2, p3, p4];
        const mimes = [mt1, mt2, mt3, mt4, mt5];
        const pluginArray = __makePluginArray(plugins);
        const mimeArray = __makeMimeTypeArray(mimes);
        const navProto = Object.getPrototypeOf(navigator);
        try {{
            Object.defineProperty(navigator, 'plugins', {{
                value: pluginArray,
                writable: false,
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(navProto, 'plugins', {{
                get: function() {{ return pluginArray; }},
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(navigator, 'mimeTypes', {{
                value: mimeArray,
                writable: false,
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(navProto, 'mimeTypes', {{
                get: function() {{ return mimeArray; }},
                configurable: true
            }});
        }} catch(e) {{}}
    }} catch(e) {{}}

    // (e) navigator.hardwareConcurrency 设置
    try {{
        const target = Object.getPrototypeOf(navigator);
        try {{
            Object.defineProperty(navigator, 'hardwareConcurrency', {{
                value: __opts.hardwareConcurrency,
                writable: true,
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(target, 'hardwareConcurrency', {{
                get: function() {{ return __opts.hardwareConcurrency; }},
                configurable: true
            }});
        }} catch(e) {{}}
    }} catch(e) {{}}

    // navigator.languages 设置
    try {{
        const langTarget = Object.getPrototypeOf(navigator);
        try {{
            Object.defineProperty(navigator, 'languages', {{
                value: Object.freeze(__opts.languages.slice()),
                writable: false,
                configurable: true
            }});
        }} catch(e) {{}}
        try {{
            Object.defineProperty(langTarget, 'languages', {{
                get: function() {{ return Object.freeze(__opts.languages.slice()); }},
                configurable: true
            }});
        }} catch(e) {{}}
        if (__opts.languages.length > 0) {{
            try {{
                Object.defineProperty(navigator, 'language', {{
                    value: __opts.languages[0],
                    configurable: true
                }});
            }} catch(e) {{}}
            try {{
                Object.defineProperty(langTarget, 'language', {{
                    get: function() {{ return __opts.languages[0]; }},
                    configurable: true
                }});
            }} catch(e) {{}}
        }}
    }} catch(e) {{}}

    // (f) Function.prototype.toString 修补（对已 patch 的函数确保 native code 展示）
    try {{
        const origToString = Function.prototype.toString;
        __patchToString(origToString, 'toString');
        const newToString = function() {{
            if (__patched.has(this)) {{
                const fnName = (this.name || '').toString();
                return 'function ' + fnName + '() {{ [native code] }}';
            }}
            return origToString.apply(this, arguments);
        }};
        __patchToString(newToString, 'toString');
        Function.prototype.toString = newToString;
    }} catch(e) {{}}

    // (g) 错误堆栈清理
    try {{
        const origPrepare = Error.prepareStackTrace;
        const filterStack = function(stack) {{
            if (!stack) return stack;
            if (typeof stack === 'string') {{
                return stack.split('\\n').filter(function(line) {{
                    if (line.indexOf('Proxy') !== -1) return false;
                    if (line.indexOf('Reflect.') !== -1) return false;
                    if (line.indexOf('apply_stealth') !== -1) return false;
                    return true;
                }}).join('\\n');
            }}
            if (Array.isArray(stack)) {{
                return stack.filter(function(frame) {{
                    try {{
                        const s = frame.toString ? frame.toString() : String(frame);
                        if (s.indexOf('Proxy') !== -1) return false;
                        if (s.indexOf('Reflect.') !== -1) return false;
                        if (s.indexOf('apply_stealth') !== -1) return false;
                    }} catch(e) {{}}
                    return true;
                }});
            }}
            return stack;
        }};
        Error.prepareStackTrace = function(err, structuredStack) {{
            if (origPrepare) {{
                return origPrepare(err, filterStack(structuredStack));
            }}
            return filterStack(structuredStack);
        }};
        try {{
            window.addEventListener('error', function(evt) {{
                try {{
                    if (evt.error && evt.error.stack) {{
                        Object.defineProperty(evt.error, 'stack', {{
                            value: filterStack(evt.error.stack),
                            configurable: true,
                            writable: true
                        }});
                    }}
                }} catch(e) {{}}
            }}, true);
            window.addEventListener('unhandledrejection', function(evt) {{
                try {{
                    const reason = evt.reason;
                    if (reason && reason.stack) {{
                        Object.defineProperty(reason, 'stack', {{
                            value: filterStack(reason.stack),
                            configurable: true,
                            writable: true
                        }});
                    }}
                }} catch(e) {{}}
            }}, true);
        }} catch(e) {{}}
    }} catch(e) {{}}
}})();
"""


# ============================================================================
# 公共 API
# ============================================================================
def apply_stealth(
    context_or_page: Union[BrowserContext, Page],
    stealth_opts: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Dict[str, Any], int]:
    """
    通过 add_init_script 注入 JS 伪装脚本。

    参数:
        context_or_page: BrowserContext 或 Page 实例
        stealth_opts: 指纹配置，None 则调用 random_stealth_opts()

    返回:
        (success: bool, summary: dict, elapsed_ms: int)
    """
    start = time.perf_counter()
    opts = stealth_opts or random_stealth_opts()
    summary = {
        "languages": opts.get("languages"),
        "vendor": opts.get("vendor"),
        "renderer": opts.get("renderer"),
        "hardware_concurrency": opts.get("hardware_concurrency"),
        "timezone": opts.get("timezone"),
        "target_type": None,
        "injected": False,
    }
    try:
        script = _build_stealth_script(opts)
        if isinstance(context_or_page, BrowserContext):
            summary["target_type"] = "BrowserContext"
            context_or_page.add_init_script(script)
            if opts.get("timezone"):
                try:
                    context_or_page.set_default_timeout(context_or_page.default_timeout if hasattr(context_or_page, "default_timeout") else 30000)
                except Exception:
                    pass
            summary["injected"] = True
        elif isinstance(context_or_page, Page):
            summary["target_type"] = "Page"
            context_or_page.add_init_script(script)
            summary["injected"] = True
        else:
            logger.error(f"[Stealth] 非法目标类型: {type(context_or_page)}")
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return False, summary, elapsed_ms
        if opts.get("timezone") and isinstance(context_or_page, BrowserContext):
            try:
                context_or_page.set_default_timeout(context_or_page.default_timeout if hasattr(context_or_page, "default_timeout") else 30000)
            except Exception:
                pass
        logger.info(
            f"[Stealth] 注入成功 | target={summary['target_type']} | "
            f"lang={opts.get('languages')[0] if opts.get('languages') else 'N/A'} | "
            f"hw={opts.get('hardware_concurrency')} | "
            f"gpu={opts.get('renderer')[:30] if opts.get('renderer') else 'N/A'}"
        )
        success = True
    except Exception as e:
        logger.error(f"[Stealth] 注入失败: {e}")
        summary["error"] = str(e)
        success = False
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return success, summary, elapsed_ms


def get_fingerprint_summary(page: Page) -> Dict[str, Any]:
    """
    调用 page.evaluate 读取当前指纹。

    返回:
        {webdriver, plugins_len, chrome_csi_exists, webgl_renderer, languages, hardware_concurrency}
    """
    result = {
        "webdriver": None,
        "plugins_len": 0,
        "chrome_csi_exists": False,
        "webgl_renderer": None,
        "languages": None,
        "hardware_concurrency": None,
    }
    try:
        data = page.evaluate("""() => {
            const r = {
                webdriver: null,
                plugins_len: 0,
                chrome_csi_exists: false,
                webgl_renderer: null,
                languages: null,
                hardware_concurrency: null
            };
            try { r.webdriver = navigator.webdriver; } catch(e) {}
            try { r.plugins_len = (navigator.plugins && navigator.plugins.length) || 0; } catch(e) {}
            try {
                r.chrome_csi_exists = !!(window.chrome && typeof window.chrome.csi === 'function');
            } catch(e) {}
            try {
                const canvas = document.createElement('canvas');
                const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
                if (gl) {
                    const dbg = gl.getExtension('WEBGL_debug_renderer_info');
                    if (dbg) {
                        r.webgl_renderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
                    } else {
                        r.webgl_renderer = gl.getParameter(gl.RENDERER);
                    }
                }
            } catch(e) { r.webgl_renderer = null; }
            try { r.languages = Array.prototype.slice.call(navigator.languages || []); } catch(e) {}
            try { r.hardware_concurrency = navigator.hardwareConcurrency; } catch(e) {}
            return r;
        }""")
        result.update(data)
    except Exception as e:
        logger.warning(f"[Stealth] 读取指纹失败: {e}")
    return result
