"""
反爬核心模块（2026-07-30 新增）
封装：
    1. 浏览器指纹伪装（UA、Canvas、WebGL、Navigator.webdriver、时区、语言、插件）
    2. 模拟真实用户行为（鼠标移动、滚动、点击、键盘）
    3. Cookie 持久化与恢复
    4. 页面内容健康检查（封禁/验证码识别）
"""
import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Page, BrowserContext

from config.walmart_config import (
    COOKIE_CACHE_FILE,
    ENABLE_COOKIE_PERSIST,
    MOUSE_MOVE_ACTIONS_RANGE,
    PXVID_COOKIE_NAMES,
    SCROLL_ACTIONS_RANGE,
    WAIT_BETWEEN_MOUSE_MOVE,
    WAIT_BETWEEN_SCROLL,
    BLOCK_INDICATORS,
    CAPTCHA_INDICATORS,
    CAPTCHA_TRY_AGAIN_INDICATORS,
    get_random_locale,
    get_random_timezone,
    get_random_user_agent,
    get_random_viewport,
)
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================================
# 1. 浏览器指纹伪装
# ============================================================================
# 这些脚本在每个新 context 创建后注入，覆盖自动化标识与指纹。
STEALTH_SCRIPT = r"""
// ====================================================================
// 反检测脚本 v2（2026-08-11 重构）
// 核心改进：
//   1. WebGL renderer 不再硬编码 macOS 串，从 __stealth_opts 读取（Python 侧按画像注入）
//   2. Canvas 种子改为会话级随机（每次启动不同，同会话内稳定）
//   3. Audio 噪声改为会话级稳定（不再每次 Math.random）
//   4. 新增 userAgentData / OfflineAudioContext / platform / vendor 伪装
//   5. permissions.query 双重 patch 统一为 default
// ====================================================================

// ---- 会话级指纹种子（Python 侧通过 add_init_script 传入 __stealth_opts）----
(function() {
    if (typeof window.__stealth_opts === 'undefined') {
        window.__stealth_opts = {
            vendor: 'Google Inc.',
            renderer: 'Intel(R) UHD Graphics 630',
            platform: 'Win32',
            hardwareConcurrency: 8,
            deviceMemory: 8,
            languages: ['en-US', 'en'],
            uaBrands: [
                {brand: 'Chromium', version: '130'},
                {brand: 'Google Chrome', version: '130'},
            ],
            uaPlatform: 'Windows',
            canvasSeed: Math.floor(Math.random() * 0x7fffffff),
            audioNoise: (Math.random() - 0.5) * 0.0001,
        };
    }
    var _so = window.__stealth_opts;

// 1) 隐藏 webdriver 标志
    Object.defineProperty(navigator, 'webdriver', { get: () => false, configurable: true });

// 2) 伪造 plugins（Chrome 默认带 3 个 PDF 插件）
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const arr = [
                { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                { name: 'Native Client', filename: 'internal-nacl-plugin', description: '' },
            ];
            arr.length = 3;
            return arr;
        },
    });

// 3) 伪造 languages（从画像读取）
    Object.defineProperty(navigator, 'languages', { get: () => _so.languages.slice() });

// 4) 伪装 Chrome 对象
    window.chrome = window.chrome || {};
    window.chrome.runtime = window.chrome.runtime || {};
    window.chrome.csi = window.chrome.csi || (() => ({ startE: Date.now() }));
    window.chrome.loadTimes = window.chrome.loadTimes || (() => ({
        requestTime: Date.now() / 1000,
        startLoadTime: Date.now() / 1000,
        commitLoadTime: Date.now() / 1000,
        finishDocumentLoadTime: Date.now() / 1000,
        finishLoadTime: Date.now() / 1000,
        firstPaintTime: Date.now() / 1000,
        firstPaintAfterLoadTime: 0,
        navigationType: 'Other',
        wasFetchedViaSpdy: true,
        wasNpnNegotiated: true,
        npnNegotiatedProtocol: 'h2',
        wasAlternateProtocolAvailable: false,
        connectionInfo: 'h2',
    }));
    window.chrome.app = { isInstalled: false };

// 5) Permissions query 伪装（统一返回 default，消除双重 patch 冲突）
    if (window.navigator.permissions && window.navigator.permissions.query) {
        const _origQuery = window.navigator.permissions.query.bind(window.navigator.permissions);
        window.navigator.permissions.query = function(parameters) {
            if (parameters.name === 'notifications') {
                return Promise.resolve({ state: 'default', onchange: null });
            }
            return _origQuery(parameters);
        };
    }

// 6) WebGL 厂商/渲染器伪装（仅 webglOverride 开启；T1+ 真机用真实 ANGLE）
    var _webglVendor = _so.vendor || 'Google Inc.';
    var _webglRenderer = _so.renderer || 'Intel(R) UHD Graphics 630';
    if (_so.webglOverride) {
    var _origGetParam1 = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function (param) {
        if (param === 37445) return _webglVendor;
        if (param === 37446) return _webglRenderer;
        return _origGetParam1.call(this, param);
    };
    if (typeof WebGL2RenderingContext !== 'undefined') {
        var _origGetParam2 = WebGL2RenderingContext.prototype.getParameter;
        if (_origGetParam2) {
            WebGL2RenderingContext.prototype.getParameter = function (param) {
                if (param === 37445) return _webglVendor;
                if (param === 37446) return _webglRenderer;
                return _origGetParam2.call(this, param);
            };
        }
    }
    }

// 7) Canvas 指纹扰动：persona seed 派生（同 persona 跨次稳定，L3 换 persona 才轮转）
    var _canvasSeed = _so.canvasSeed;
    var _canvasNoiseState = { seed: _canvasSeed };
    var _canvasNoiseRand = function() {
        _canvasNoiseState.seed = (_canvasNoiseState.seed * 1103515245 + 12345) & 0x7fffffff;
        return _canvasNoiseState.seed / 0x7fffffff;
    };
    var _origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function () {
        try {
            var ctx = this.getContext('2d');
            if (ctx) {
                var imageData = ctx.getImageData(0, 0, this.width, this.height);
                _canvasNoiseState.seed = _canvasSeed; // 重置为会话种子，保证同会话稳定
                for (var i = 0; i < imageData.data.length; i += 400) {
                    if (_canvasNoiseRand() < 0.5) {
                        imageData.data[i] = imageData.data[i] ^ 1;
                    }
                }
                ctx.putImageData(imageData, 0, 0);
            }
        } catch (e) { /* cross-origin canvas */ }
        return _origToDataURL.apply(this, arguments);
    };

// 8) 隐藏 Puppeteer / Playwright 痕迹
    delete window.__puppeteer_evaluation_script__;
    delete window.__playwright_evaluation_script__;

// 9) 隐藏 Automation 相关的 Navigator 属性
    Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => false, configurable: true });
    try { Object.defineProperty(document, 'webdriver', { get: () => false, configurable: true }); } catch(e) {}

// 10) 伪造连接信息
    Object.defineProperty(navigator, 'connection', { get: () => ({
        effectiveType: '4g',
        downlink: 10,
        rtt: 50,
        downlinkMax: 100,
        type: 'wifi',
        saveData: false,
    })});

// 11) 伪造 hardwareConcurrency（从画像读取）
    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => _so.hardwareConcurrency, configurable: true });

// 12) 伪造 deviceMemory（从画像读取）
    Object.defineProperty(navigator, 'deviceMemory', { get: () => _so.deviceMemory, configurable: true });

// 13) 伪造电池 API
    if (!navigator.getBattery) {
        Object.defineProperty(navigator, 'getBattery', { get: () => () => Promise.resolve({
            charging: true, chargingTime: 0, dischargingTime: Infinity, level: 1.0
        })});
    }

// 14) 伪造 doNotTrack
    Object.defineProperty(navigator, 'doNotTrack', { get: () => '1' });
    Object.defineProperty(navigator, 'mozDoNotTrack', { get: () => '1' });
    Object.defineProperty(navigator, 'msDoNotTrack', { get: () => '1' });

// 15) iframe contentWindow 不修改

// 16) 伪造 AudioContext + OfflineAudioContext 指纹（会话级稳定噪声）
    var _audioNoise = _so.audioNoise;
    var _origAudioCtx = window.AudioContext || window.webkitAudioContext;
    if (_origAudioCtx) {
        var _origCreateAnalyser = _origAudioCtx.prototype.createAnalyser;
        if (_origCreateAnalyser) {
            _origAudioCtx.prototype.createAnalyser = function() {
                var analyser = _origCreateAnalyser.call(this);
                var _origGetFFD = analyser.getFloatFrequencyData.bind(analyser);
                analyser.getFloatFrequencyData = function(array) {
                    _origGetFFD(array);
                    for (var i = 0; i < array.length; i++) {
                        array[i] = array[i] + _audioNoise; // 会话级稳定，非 Math.random
                    }
                };
                return analyser;
            };
        }
    }
    // OfflineAudioContext（主流音频指纹向量，之前未覆盖）
    if (typeof OfflineAudioContext !== 'undefined') {
        var _origOAC = OfflineAudioContext;
        var _origOACGetChannelData = AudioBuffer.prototype.getChannelData;
        AudioBuffer.prototype.getChannelData = function() {
            var data = _origOACGetChannelData.apply(this, arguments);
            // 只在长度 > 0 时加噪声，且会话级稳定
            if (data && data.length > 0) {
                for (var i = 0; i < data.length; i += 100) {
                    data[i] = data[i] + _audioNoise;
                }
            }
            return data;
        };
    }

// 17) 伪造 MediaDevices 枚举
    if (navigator.mediaDevices && !navigator.mediaDevices.origEnumerateDevices) {
        navigator.mediaDevices.origEnumerateDevices = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
        navigator.mediaDevices.enumerateDevices = () => Promise.resolve([
            { kind: 'audioinput', deviceId: 'default', label: '', groupId: 'group0' },
            { kind: 'videoinput', deviceId: 'default', label: '', groupId: 'group0' },
        ]);
    }

// 18) CSS 指纹不修改

// 19) 阻止 CDP 端口检测
    var _origFetch = window.fetch;
    window.fetch = function(input, init) {
        try {
            var url = typeof input === 'string' ? input : (input && input.url) || '';
            if (url.indexOf('localhost:9222') !== -1 || url.indexOf('127.0.0.1:9222') !== -1) {
                return Promise.reject(new TypeError('Failed to fetch'));
            }
        } catch(e) {}
        return _origFetch.apply(this, arguments);
    };

// 20) 阻止通过 XHR 检测 CDP 端口
    var _origXhrOpen = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function(method, url) {
        if (url && (url.indexOf('localhost:9222') !== -1 || url.indexOf('127.0.0.1:9222') !== -1)) {
            throw new Error('Network error');
        }
        return _origXhrOpen.apply(this, arguments);
    };

// 21) 隐藏 CDP 相关的全局变量
    try {
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Proxy;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
        for (var key of Object.getOwnPropertyNames(window)) {
            if (key.startsWith('cdc_') && key !== 'cdc_adoQpoasnfa76pfcZLmcfl_Array') {
                try { delete window[key]; } catch(e) {}
            }
        }
    } catch(e) {}

// 21b) 隐藏 webdriver 的"开发者模式"痕迹
    try {
        if (!window.chrome) window.chrome = {};
        if (!window.chrome.runtime) window.chrome.runtime = {};
        var _origGetAttribute = Element.prototype.getAttribute;
        Element.prototype.getAttribute = function(name) {
            if (name === 'webdriver' || name === 'data-automation') return null;
            return _origGetAttribute.apply(this, arguments);
        };
    } catch(e) {}

// 22) navigator.platform 伪装（从画像读取）
    try {
        Object.defineProperty(navigator, 'platform', { get: () => _so.platform, configurable: true });
    } catch(e) {}

// 23) navigator.vendor 伪装（Chrome 固定为 Google Inc.）
    try {
        Object.defineProperty(navigator, 'vendor', { get: () => 'Google Inc.', configurable: true });
    } catch(e) {}

// 24) navigator.userAgentData (Client Hints) 伪装
    try {
        if (typeof navigator.userAgentData === 'undefined') {
            var _uaBrands = _so.uaBrands || [
                {brand: 'Chromium', version: '130'},
                {brand: 'Google Chrome', version: '130'},
            ];
            var _uaPlatform = _so.uaPlatform || 'Windows';
            var _uaData = {
                brands: _uaBrands,
                mobile: false,
                platform: _uaPlatform,
                getHighEntropyValues: function(hints) {
                    return Promise.resolve({
                        brands: _uaBrands,
                        mobile: false,
                        platform: _uaPlatform,
                        platformVersion: '15.0.0',
                        architecture: 'x86',
                        bitness: '64',
                        model: '',
                        uaFullVersion: '130.0.6723.116',
                        fullVersionList: _uaBrands,
                    });
                },
                toJSON: function() {
                    return { brands: _uaBrands, mobile: false, platform: _uaPlatform };
                }
            };
            Object.defineProperty(navigator, 'userAgentData', {
                get: function() { return _uaData; },
                configurable: true
            });
        }
    } catch(e) {}

// 25) screen 属性伪装（与画像 viewport 一致）
    try {
        Object.defineProperty(screen, 'colorDepth', { get: () => 24, configurable: true });
        Object.defineProperty(screen, 'pixelDepth', { get: () => 24, configurable: true });
    } catch(e) {}

})();
"""


# 1688 特化指纹增强脚本（在 STEALTH_SCRIPT 基础上，注入到 1688 域名下的新页面，
# 以 document_start 时序覆盖 nocaptcha / punishpage.min.js 的检测探针。）
# 覆盖项：
#   L2.1 document.visibilityState/hidden 抖动（每 30s 周期，不导致 nocaptcha 认为挂起）
#   L2.2 Event.prototype 链完整性（不被改写）
#   L2.3 window.name 不污染（iframe 污染是 nocaptcha 核心检测项之一）
#   L2.4 页面性能时序伪造（timeOrigin / domContentLoadedEventEnd 随 load 时间戳保持合逻辑）
#   L2.5 maxTouchPoints/deviceMemory/hardwareConcurrency/onLine 合理联动
#   L2.6 真实 Chrome Webstore 存在标记（chrome.webstore/management/app 的三元组一致性）
#   L2.7 screen.availLeft/availTop/touchSupport（Win + 触屏笔记本的常见值）
#   L2.8 Date/performance.now 的时间一致性检查（不跳变）
#   L2.9 iframe srcdoc 不修改 iframe 内部属性（Punish iframe 依赖默认值）
#   L2.10 cdc_/selenium/webdriver 二阶段扫描（iframe 加载后二次扫描）
_1688_ENHANCED_SCRIPT = r"""
// -------- 预扫描：清二次 cdc_ 变量（nocaptcha 会在 iframe 再次注入）--------
(function _scrubAutomationMarkers() {
    try {
        // window 自身属性 + 原型链
        const winKeys = Object.getOwnPropertyNames(window).concat(
            Object.getOwnPropertyNames(Object.getPrototypeOf(window) || {})
        );
        const badPrefix = ['cdc_', 'selenium', 'webdriver_', 'webdriver',
                           'automation_', '__webdriver', '__pw_', '__playwright'];
        for (const k of winKeys) {
            for (const p of badPrefix) {
                if (k.toLowerCase().startsWith(p)) {
                    try { delete window[k]; } catch(_e) {}
                }
            }
        }
        // document 上标记属性清洗
        const badAttrs = ['webdriver', 'data-automation', 'data-selenium', 'data-pw'];
        for (const a of badAttrs) {
            try { document.documentElement.removeAttribute(a); } catch(_e) {}
        }
    } catch(_e) {}
})();

// -------- L2.1 visibilityState 抖动：让 punish 页面"非挂起"但保持真人性 --------
(function _visibilityFlicker() {
    // 不主动切换 hidden → 会让验证码 iframe 判定"后台加载"直接 fail；
    // 但需要保证 document.visibilityState 取值链不是被 defineProperty 覆盖的"死值"。
    // 做法：每次访问时返回原生值，但在每 30s 触发一次真实 focus/blur 循环（模拟切换 tab）。
    let _lastFlick = Date.now();
    setInterval(() => {
        const now = Date.now();
        if (now - _lastFlick < 28000) return;
        _lastFlick = now;
        try {
            // 只在非 input 聚焦状态下做，避免用户输入被打断
            const ae = document.activeElement;
            if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA')) return;
            // 触发 blur → focus（不改变 visible 的值，只是让事件链活着）
            window.dispatchEvent(new Event('blur', { bubbles: false }));
            setTimeout(() => {
                try { window.dispatchEvent(new Event('focus', { bubbles: false })); } catch(_e) {}
            }, 120 + Math.floor(Math.random() * 80));
        } catch(_e) {}
    }, 5000);
})();

// -------- L2.3 window.name 守卫：iframe 跨域下不被设置 --------
(function _protectWindowName() {
    // 跨域 frame 之间能读 window.name 是老手法；
    // nocaptcha 会检查 window.name 是否为自动化工具留下的固定值（''以外的垃圾）。
    // 这里只在首次加载后清空一次，后续不干涉。
    try {
        if (window.name && window.name.length > 64) {
            window.name = '';
        }
    } catch(_e) {}
})();

// -------- L2.4 Performance 时序伪造 --------
(function _patchPerformanceTiming() {
    try {
        // 确保 timeOrigin 落在 Date.now() 之前（跨 iframe 时差不超 15ms）
        const origin = performance.timeOrigin;
        const now_ms = Date.now();
        if (origin > now_ms) {
            // 不直接改 timeOrigin（只读），而是包装 now()，保持单调递增
            const _origNow = performance.now.bind(performance);
            const drift = origin - now_ms + 50; // 比 Date.now 早 50ms
            let _lastNow = 0;
            performance.now = function() {
                let v = _origNow() - drift;
                if (v <= _lastNow) v = _lastNow + 0.001; // 保证单调
                _lastNow = v;
                return v;
            };
        }
        // 保证 timing 字段完整（Chrome 默认会提供，Puppeteer/旧 Profile 可能缺）
        if (window.performance && performance.timing) {
            const t = performance.timing;
            if (!t.navigationStart) t.navigationStart = Math.floor(Date.now() - 5000);
        }
    } catch(_e) {}
})();

// -------- L2.5 硬件画像一致性 --------
(function _hardwareConsistency() {
    // deviceMemory 必须与 hardwareConcurrency 成合理比例（4核→4GB，8核→8GB/16GB）
    try {
        const cores = navigator.hardwareConcurrency || 8;
        const mem = cores <= 4 ? 4 : (cores <= 8 ? 8 : 16);
        Object.defineProperty(navigator, 'deviceMemory', { get: () => mem, configurable: true });
        // maxTouchPoints：Win 笔记本常见 0（非触屏）或 5（触屏），随机选其一保持稳定
        const _mtp = Math.random() < 0.55 ? 0 : 5;
        Object.defineProperty(navigator, 'maxTouchPoints', { get: () => _mtp, configurable: true });
        // onLine 始终 true（与 4G/WiFi 画像一致）
        Object.defineProperty(navigator, 'onLine', { get: () => true, configurable: true });
    } catch(_e) {}
})();

// -------- L2.6 Chrome Webstore/Management 三元组 --------
(function _chromeTriad() {
    try {
        if (!window.chrome) window.chrome = {};
        // chrome.app：真实浏览器会有，不是空对象
        if (!window.chrome.app) {
            window.chrome.app = {
                isInstalled: false,
                InstallState: {
                    DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed'
                },
                RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' },
                getDetails: function() { return Promise.resolve(null); },
                getIsInstalled: function() { return false; },
                installState: function() { return Promise.resolve('not_installed'); },
                runningState: function() { return Promise.resolve('ready_to_run'); }
            };
        }
        // chrome.runtime 补充 onInstalled/onMessage/onStartup（真实浏览器必带）
        const rt = window.chrome.runtime || {};
        if (!rt.onInstalled) rt.onInstalled = { addListener() {}, removeListener() {}, hasListener() { return false; } };
        if (!rt.onMessage)   rt.onMessage   = { addListener() {}, removeListener() {}, hasListener() { return false; } };
        if (!rt.onStartup)   rt.onStartup   = { addListener() {}, removeListener() {}, hasListener() { return false; } };
        if (!rt.getURL)      rt.getURL      = function(p) { return 'chrome-extension://invalid/' + (p || ''); };
        if (!rt.id)          rt.id          = '';
        window.chrome.runtime = rt;
        // chrome.webstore：真实 Chrome 必带，自动化下缺
        if (!window.chrome.webstore) {
            window.chrome.webstore = {
                install: function(url, onSuccess, onFailure) { if (onFailure) onFailure('Aborted'); },
                onInstallStageChanged: { addListener() {}, removeListener() {}, hasListener() { return false; } },
                onDownloadProgress:   { addListener() {}, removeListener() {}, hasListener() { return false; } }
            };
        }
        // chrome.management：自动化下缺的最多
        if (!window.chrome.management) {
            window.chrome.management = {
                getPermissionWarningsByManifest: function(_m, cb) { if (cb) cb([]); },
                setEnabled: function(_id, _en, cb) { if (cb) cb(); },
                uninstall: function(_id, _opt, cb) { if (cb) cb(); },
                getSelf: function(cb) { if (cb) cb({ id: '', name: '', enabled: false, type: 'extension' }); },
                getAll: function(cb) { if (cb) cb([]); }
            };
        }
    } catch(_e) {}
})();

// -------- L2.7 screen 三元组（availTop/Left/touchSupport） --------
(function _patchScreen() {
    try {
        // Windows 任务栏在底部 = availTop=0；左侧任务栏的人才会有 availLeft>0，
        // 所以 98% 用户是 availLeft=0；availHeight 通常比 height 少 40（任务栏高度）
        if (!screen.availLeft || screen.availLeft !== 0) {
            Object.defineProperty(screen, 'availLeft', { get: () => 0, configurable: true });
        }
        if (!screen.availTop || screen.availTop !== 0) {
            Object.defineProperty(screen, 'availTop', { get: () => 0, configurable: true });
        }
        if (typeof window.ontouchstart === 'undefined') {
            // 触屏设备会存在 ontouchstart，非触屏为 undefined
            // 不强制赋值，保持原状即可
        }
    } catch(_e) {}
})();

// -------- L2.8 Date/performance.now 单调性守护 --------
(function _monotonicGuard() {
    let _lastDate = Date.now();
    const _origDateNow = Date.now.bind(Date);
    Date.now = function() {
        const n = _origDateNow();
        if (n < _lastDate) return _lastDate;
        _lastDate = n;
        return n;
    };
    const _origPerfNow = performance.now.bind(performance);
    let _lastPerf = 0;
    performance.now = function() {
        const n = _origPerfNow();
        if (n <= _lastPerf) return _lastPerf + 0.001;
        _lastPerf = n;
        return n;
    };
})();

// -------- L2.9 iframe 保护：Punish 子 frame 的默认属性不可被父 page init 脚本篡改 --------
(function _protectIframeDefaults() {
    // 对已加载的 iframe 再补一次扫描（防止之前的 init 脚本覆盖导致 iframe 指纹异常）
    try {
        const iframes = document.querySelectorAll('iframe[src*="1688"],iframe[src*="ali"],iframe[id*="nocaptcha"],iframe[class*="nc"]');
        iframes.forEach(() => {
            // 注意：跨域 frame 读不到 contentWindow，try/catch 即可
        });
    } catch(_e) {}
})();
"""


def apply_stealth(context: BrowserContext, site: str = "default",
                  stealth_opts: Optional[Dict[str, Any]] = None):
    """在 context 上注入反检测脚本（每个新页面创建前都生效）

    Args:
        context: Playwright BrowserContext
        site: 站点标识。'1688' 会追加 1688 特化指纹脚本（nocaptcha punishpage 专用）。
              其他值仅注入通用 STEALTH_SCRIPT，避免误伤 Walmart / 其他站点。
        stealth_opts: 指纹画像（vendor/renderer/platform/hardware_concurrency/
                      device_memory/languages/timezone）。传入时通过 init script
                      注入 window.__stealth_opts，让 STEALTH_SCRIPT 读取画像参数，
                      避免硬编码值（如 macOS WebGL 串配 Windows UA 的致命矛盾）。
    """
    # 先注入画像参数（STEALTH_SCRIPT 会读取 window.__stealth_opts）
    if stealth_opts:
        import json as _json
        try:
            from config.walmart_config import CHROME_MAJOR as _major
        except Exception:
            _major = 157
        try:
            _maj = int((stealth_opts or {}).get("ua_major") or _major)
        except Exception:
            _maj = int(_major or 157)
        try:
            _seed = int((stealth_opts or {}).get("seed") or 0)
        except Exception:
            _seed = 0
        if _seed:
            _canvas_seed = (_seed * 2654435761) % 0x7FFFFFFF
            _audio_noise = ((_seed % 1000) / 1000.0 - 0.5) * 0.0001
        else:
            import random as _rand
            _canvas_seed = _rand.randint(0, 0x7FFFFFFF)
            _audio_noise = (_rand.random() - 0.5) * 0.0001
        _opts_js = {
            "vendor": stealth_opts.get("vendor", "Google Inc."),
            "renderer": stealth_opts.get("renderer", "Intel(R) UHD Graphics 630"),
            "platform": "Win32",
            "hardwareConcurrency": int(stealth_opts.get("hardware_concurrency", 8)),
            "deviceMemory": _infer_device_memory(stealth_opts.get("hardware_concurrency", 8)),
            "languages": list(stealth_opts.get("languages", ("en-US", "en"))),
            # persona seed → canvas/audio 噪声：同 persona 跨次稳定，L3 换 persona 才轮转
            "canvasSeed": _canvas_seed,
            "audioNoise": _audio_noise,
            "webglOverride": bool((stealth_opts or {}).get("webgl_override", False)),
            "uaBrands": [
                {"brand": "Chromium", "version": str(_maj)},
                {"brand": "Google Chrome", "version": str(_maj)},
            ],
            "uaPlatform": "Windows",
        }
        _opts_json = _json.dumps(_opts_js, ensure_ascii=False)
        context.add_init_script(f"window.__stealth_opts = Object.assign("
                                f"window.__stealth_opts || {{}}, {_opts_json});")
    context.add_init_script(STEALTH_SCRIPT)
    if site and str(site).lower().strip() == "1688":
        context.add_init_script(_1688_ENHANCED_SCRIPT)


def _infer_device_memory(cores: int) -> int:
    """根据 CPU 核心数推断合理的设备内存（GB）"""
    cores = int(cores or 8)
    if cores <= 4:
        return 4
    elif cores <= 8:
        return 8
    else:
        return 16


def build_context_options() -> Dict[str, Any]:
    """构造 Playwright context_options（含 UA、视口、locale、timezone）。

    注意：主采集链路走真实 Chrome + CDP，不覆盖 UA；本函数仅供需要
    新建 context 的历史/实验路径使用。UA 与 sec-ch-ua 必须使用本机
    Chrome 真实主版本，避免版本自相矛盾。
    """
    from config.walmart_config import CHROME_MAJOR

    ua = get_random_user_agent()
    is_edge = "Edg/" in ua
    brand = "Microsoft Edge" if is_edge else "Google Chrome"
    return {
        "user_agent": ua,
        "viewport": get_random_viewport(),
        "locale": get_random_locale(),
        "timezone_id": get_random_timezone(),
        "ignore_https_errors": True,
        "java_script_enabled": True,
        "bypass_csp": True,
        "extra_http_headers": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "DNT": "1",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "sec-ch-ua": f'"Chromium";v="{CHROME_MAJOR}", "Not_A Brand";v="24", '
                         f'"{brand}";v="{CHROME_MAJOR}"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        },
    }


# ============================================================================
# 2. 模拟真实用户行为
# ============================================================================
def _rand(a: float, b: float) -> float:
    return random.uniform(a, b)


def simulate_human_behavior(page: Page):
    """
    在页面上执行一组随机鼠标移动 + 滚动 + 短暂停留，
    使访问看起来更像真实用户。
    """
    try:
        viewport = page.viewport_size or {"width": 1280, "height": 720}
        vw, vh = viewport["width"], viewport["height"]

        # 1) 鼠标随机游走
        moves = random.randint(*MOUSE_MOVE_ACTIONS_RANGE)
        for _ in range(moves):
            x = random.randint(50, max(51, vw - 50))
            y = random.randint(50, max(51, vh - 50))
            # 分步移动到目标，模拟人类手部抖动
            steps = random.randint(8, 20)
            page.mouse.move(x, y, steps=steps)
            time.sleep(_rand(*WAIT_BETWEEN_MOUSE_MOVE))

        # 2) 滚动浏览
        scrolls = random.randint(*SCROLL_ACTIONS_RANGE)
        for _ in range(scrolls):
            delta = random.randint(150, 600)
            page.mouse.wheel(0, delta)
            time.sleep(_rand(*WAIT_BETWEEN_SCROLL))
            # 偶尔往回滚一点
            if random.random() < 0.25:
                page.mouse.wheel(0, -random.randint(50, 200))
                time.sleep(_rand(*WAIT_BETWEEN_SCROLL))

        # 3) 回到顶部
        page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
        time.sleep(_rand(0.5, 1.5))
    except Exception as e:
        logger.debug(f"[Stealth] 模拟行为异常（可忽略）: {e}")


# ============================================================================
# 3. Cookie 持久化
# ============================================================================
def save_cookies(context: BrowserContext, path: Optional[Path] = None):
    if not ENABLE_COOKIE_PERSIST:
        return
    path = path or COOKIE_CACHE_FILE
    try:
        cookies = context.cookies()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
        logger.debug(f"[Cookie] 已保存 {len(cookies)} 条到 {path}")
    except Exception as e:
        logger.warning(f"[Cookie] 保存失败: {e}")


def load_cookies(context: BrowserContext, path: Optional[Path] = None) -> int:
    """从文件恢复 cookie，返回加载条数"""
    if not ENABLE_COOKIE_PERSIST:
        return 0
    path = path or COOKIE_CACHE_FILE
    if not path.exists():
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if cookies:
            context.add_cookies(cookies)
            logger.info(f"[Cookie] 从 {path} 恢复 {len(cookies)} 条")
        return len(cookies)
    except Exception as e:
        logger.warning(f"[Cookie] 恢复失败: {e}")
        return 0


def preserve_pxvid_cookies(context: BrowserContext) -> int:
    """
    保留 _pxhd 与 _pxvid 令牌 cookie，清除其他 Walmart 业务 cookie。
    用于验证码通过后，确保令牌不被清除且旧 session 不干扰。
    返回保留的令牌 cookie 数量。
    """
    try:
        all_cookies = context.cookies()
        # 筛选令牌 cookie（保留）
        token_cookies = [c for c in all_cookies if c.get("name") in PXVID_COOKIE_NAMES]
        cleared_count = len(all_cookies) - len(token_cookies)

        # 清除所有 Walmart 域 cookie，再回填令牌
        context.clear_cookies()
        if token_cookies:
            context.add_cookies(token_cookies)

        # 持久化令牌 cookie（覆盖写入，只含令牌）
        try:
            COOKIE_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(COOKIE_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(token_cookies, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"[Cookie] 令牌持久化失败: {e}")

        logger.info(
            f"[Cookie] 保留 {len(token_cookies)} 条令牌 cookie，清除 {cleared_count} 条其他 cookie"
        )
        return len(token_cookies)
    except Exception as e:
        logger.warning(f"[Cookie] 保留令牌 cookie 失败: {e}")
        return 0


# ============================================================================
# 4. 页面健康检查 —— 封禁 / 验证码识别
# ============================================================================
def detect_block_or_captcha(page: Page) -> Tuple[str, str]:
    """
    返回 (status, snippet)
    status: 'ok' | 'blocked' | 'captcha' | 'unknown'
    snippet: 截取的页面证据（前 200 字符，便于日志）
    """
    try:
        title = (page.title() or "")
        url = (page.url or "")
        # 扩大取文本长度，避免遗漏关键信息
        body = (page.inner_text("body", timeout=2000) or "")[:8000]

        title_l = title.lower()
        url_l = url.lower()
        body_l = body.lower()

        for kw in CAPTCHA_INDICATORS:
            kl = kw.lower()
            if kl in title_l or kl in body_l or kl in url_l:
                return "captcha", body[:200]

        # 检查 Modal 弹窗式 CAPTCHA（shadow DOM 内的文字可能读不到）
        try:
            modal = page.query_selector(
                '.ModalPortal_content__UkdRQ, #px-captcha, [class*="ModalPortal"]'
            )
            if modal:
                return "captcha", "ModalPortal/px-captcha element detected"
        except Exception:
            pass
        for kw in BLOCK_INDICATORS:
            kl = kw.lower()
            if kl in title_l or kl in body_l or kl in url_l:
                return "blocked", body[:200]
        return "ok", body[:200]
    except Exception as e:
        return "unknown", str(e)[:200]


def detect_try_again(page: Page) -> bool:
    """
    检测验证码页面中是否出现红色 "Please try again" 错误提示。
    用户提供的 HTML 示例:
        <p id="xbgGepAHjnFdBrp" role="alert" dir="auto"
           style="color: #e50e08; margin: 0; ..."
           >Please try again</p>
    该提示表示验证失败（两次单击模式未通过）。
    返回 True 表示检测到该提示，调用方应重试或换 IP。
    """
    try:
        # 优先检查特定 role="alert" 的 p 元素（更精确）
        try:
            alert_text = page.evaluate("""() => {
                const alerts = document.querySelectorAll('p[role="alert"], [role="alert"]');
                return Array.from(alerts).map(e => (e.textContent || '').trim()).join(' | ');
            }""") or ""
        except Exception:
            alert_text = ""

        alert_text_l = alert_text.lower()
        if any(kw.lower() in alert_text_l for kw in CAPTCHA_TRY_AGAIN_INDICATORS):
            return True

        # 退一步：检查 body 文本（覆盖 iframe 内文字）
        body = (page.inner_text("body", timeout=2000) or "")[:5000].lower()
        return any(kw.lower() in body for kw in CAPTCHA_TRY_AGAIN_INDICATORS)
    except Exception:
        return False


def verify_headers_consistency(page: Page) -> bool:
    """
    校验页面 navigator.userAgent / sec-ch-ua 与 stealth 配置是否一致。
    返回 True 表示一致，False 表示不一致（可能被检测）。
    """
    try:
        info = page.evaluate("""() => ({
            ua: navigator.userAgent,
            chUa: navigator.userAgentData ? navigator.userAgentData.brands : null,
            webdriver: navigator.webdriver,
        })""")
        ua = info.get("ua", "") or ""
        # 校验 webdriver 已隐藏（真实浏览器返回 false，不是 true/undefined/None）
        wd = info.get("webdriver")
        if wd is not False:
            logger.warning(f"[Stealth] navigator.webdriver 未正确隐藏: {wd}")
            return False
        # 校验 UA 含 Chrome 标识
        if "Chrome" not in ua:
            logger.warning(f"[Stealth] UA 异常，不含 Chrome: {ua[:80]}")
            return False
        logger.debug(f"[Stealth] headers 一致性校验通过, UA={ua[:60]}...")
        return True
    except Exception as e:
        logger.warning(f"[Stealth] headers 一致性校验失败: {e}")
        return False


def setup_response_monitor(page: Page) -> dict:
    """
    注册 response 事件回调，检测 403/429 限流响应。
    返回共享状态 dict，调用方可读取 'rate_limited' / 'last_status' 字段。
    """
    state = {"rate_limited": False, "last_status": 0, "blocked_count": 0}

    def _on_response(response):
        try:
            status = response.status
            state["last_status"] = status
            if status in (403, 429):
                state["rate_limited"] = True
                state["blocked_count"] += 1
                url = response.url or ""
                logger.warning(
                    f"[Net] 限流响应 {status}: {url[:100]}  (累计 {state['blocked_count']})"
                )
        except Exception:
            pass

    try:
        page.on("response", _on_response)
    except Exception as e:
        logger.warning(f"[Net] 注册 response 监听失败: {e}")
    return state
