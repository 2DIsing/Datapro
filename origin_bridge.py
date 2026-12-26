# -*- coding: utf-8 -*-
"""
DataPro 的 Origin 助手
----------------------
网页不能直接调用 COM，所以在装了 Origin 的 Windows 电脑上运行这个小程序：它只监听本机
127.0.0.1:8765，把 DataPro 网页发来的操作（上色、格式预设、导出）转给已经打开的 Origin。

依赖:  pip install pywin32
运行:  python origin_bridge.py        （窗口开着就行，Ctrl+C 退出）

安全: 只接受 DataPro 网页发来的请求（检查 Origin 和 Host 头），也没有“执行任意 LabTalk”的接口，
每个参数都先检查再拼进脚本。网页放在别的网址时：python origin_bridge.py --allow https://你的网址

COM / LabTalk 部分来自 origin_colormap_gui.py。
"""
import argparse
import gc
import json
import math
import os
import queue
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = 1
PORT = 8765
ALLOWED = {"https://2dising.github.io"}
IDLE_RELEASE = 20       # 秒。拿着 COM 引用时 Origin 关不掉，所以闲下来就松手，下次操作再连
MAX_BODY = 4 * 1024 * 1024
_SENTINEL = -987654321.0

# Origin 进程没了以后，COM 调用会抛这些错
_COM_GONE = ("RPC_E_DISCONNECTED", "RPC_S_SERVER_UNAVAILABLE", "-2147417848",
             "-2147023174", "-2147023170", "对象已与其客户端断开", "远程过程调用失败")


class UserError(Exception):
    """要原样显示给用户的错误。"""


def _is_com_gone(e):
    s = "%r %s" % (e, e)
    return any(k in s for k in _COM_GONE)


# 可读写的图形格式属性，在 Origin 2018C 上逐个读写验证过；写入后还会回读核对
FORMAT_PROPS = [
    # (LabTalk 属性, 中文名, 分组, scope, 默认勾选)
    # 顺序要紧：page.resX/resY 必须写在 page.width/height 之后，反过来写
    # 分辨率会被 width 的写入重置回原值（实测：先 resX=300 再 width=5200，
    # 结果 resX 又变回 600）。物理尺寸 = width/resX 英寸，而右键「复制页面」
    # 粘出来的大小只由这四个值决定，所以顺序错了就等于分辨率根本没复制。
    ("page.width",          "页面宽度 (像素)",   "页面尺寸", "page",  True),
    ("page.height",         "页面高度 (像素)",   "页面尺寸", "page",  True),
    ("page.resX",           "页面分辨率 DPI X",  "页面尺寸", "page",  True),
    ("page.resY",           "页面分辨率 DPI Y",  "页面尺寸", "page",  True),
    ("page.orientation",    "纸张方向 1竖 2横",  "页面尺寸", "page",  False),
    ("page.unit",           "页面显示单位",      "页面尺寸", "page",  False),

    # layer.unit 必须排在几何量前面：同一个图层在单位1下读作 68.16(%)、
    # 单位2下读作 7.307(英寸)。只搬数值不搬单位，绘图框会被整个推出画布。
    ("layer.unit",          "图层单位 1=% 2=in 3=cm 4=mm 5=px 6=pt", "图层位置", "layer", True),
    ("layer.left",          "图层左边距",        "图层位置", "layer", True),
    ("layer.top",           "图层上边距",        "图层位置", "layer", True),
    ("layer.width",         "图层宽度",          "图层位置", "layer", True),
    ("layer.height",        "图层高度",          "图层位置", "layer", True),

    ("layer.x.thickness",   "X 轴线粗细",        "坐标轴",   "layer", True),
    ("layer.y.thickness",   "Y 轴线粗细",        "坐标轴",   "layer", True),
    ("layer.x.showAxes",    "X 轴显示 1单边 3边框", "坐标轴", "layer", True),
    ("layer.y.showAxes",    "Y 轴显示 1单边 3边框", "坐标轴", "layer", True),
    ("layer.x.color",       "X 轴颜色",          "坐标轴",   "layer", False),
    ("layer.y.color",       "Y 轴颜色",          "坐标轴",   "layer", False),

    # 实测确认（分别调到 60 导图看谁变大）：
    #   layer.x.label.pt -> X 轴“刻度数字”     xb.fsize -> X 轴“标题”
    # 这两个之前被我标反了。xb/yl/xt/yr 是四条轴的标题对象（xb.name$ == "XB"）。
    ("layer.x.label.pt",    "X 刻度数字字号",    "字体",     "layer", True),
    ("layer.y.label.pt",    "Y 刻度数字字号",    "字体",     "layer", True),
    ("layer.x.label.bold",  "X 刻度数字加粗",    "字体",     "layer", False),
    ("layer.y.label.bold",  "Y 刻度数字加粗",    "字体",     "layer", False),
    ("xb.fsize",            "X 轴标题字号(下)",  "字体",     "layer", True),
    ("yl.fsize",            "Y 轴标题字号(左)",  "字体",     "layer", True),
    ("xt.fsize",            "X 轴标题字号(上)",  "字体",     "layer", True),
    ("yr.fsize",            "Y 轴标题字号(右)",  "字体",     "layer", True),
    ("legend.fsize",        "图例字号",          "字体",     "layer", True),
    ("xb.font",             "X 轴标题字体(下)",  "字体",     "layer", False),
    ("yl.font",             "Y 轴标题字体(左)",  "字体",     "layer", False),

    ("layer.x.type",        "X 坐标 1线性 2对数", "坐标范围", "layer", False),
    ("layer.y.type",        "Y 坐标 1线性 2对数", "坐标范围", "layer", False),
    ("layer.x.from",        "X 起点",            "坐标范围", "layer", False),
    ("layer.x.to",          "X 终点",            "坐标范围", "layer", False),
    ("layer.x.inc",         "X 主刻度间隔",      "坐标范围", "layer", False),
    ("layer.y.from",        "Y 起点",            "坐标范围", "layer", False),
    ("layer.y.to",          "Y 终点",            "坐标范围", "layer", False),
    ("layer.y.inc",         "Y 主刻度间隔",      "坐标范围", "layer", False),
]

# 这些属性的单位是 pt（绝对物理长度），不会随页面尺寸缩放。
# 做屏幕校正时页面物理尺寸被改成 1/k，它们必须同步除以 k，
# 否则会出现"图大小对了、字却大了一圈"。
PT_SCALED_PROPS = ("layer.x.label.pt", "layer.y.label.pt",
                   "xb.fsize", "yl.fsize", "xt.fsize", "yr.fsize",
                   "legend.fsize",
                   "layer.x.thickness", "layer.y.thickness")


def screen_px_per_mm():
    """当前屏幕的像素/毫米。

    右键「复制页面」放进剪贴板的 EMF，其像素范围 = 页面物理尺寸 × 固定比例 ×
    这个值；而 Word/PPT 是按像素决定贴进去多大的。所以换了分辨率，同一张图粘
    出来就会变大变小。实测 1080p=3.2215、2K=4.2953，粘贴像素 350 -> 467，比值
    与这里完全吻合。
    """
    try:
        import ctypes, win32api
        dm = win32api.EnumDisplaySettings(None, -1)   # ENUM_CURRENT_SETTINGS
        px = int(dm.PelsWidth)
        dc = ctypes.windll.user32.GetDC(0)
        mm = ctypes.windll.gdi32.GetDeviceCaps(dc, 4)  # HORZSIZE, 毫米
        ctypes.windll.user32.ReleaseDC(dc, 0)
        if px and mm:
            return px / float(mm)
    except Exception:
        pass
    return None


# ======================================================================
#  参数检查：下面这些值会拼进 LabTalk，所以只放行认识的形式
# ======================================================================
def number(v, name, lo=None, hi=None):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise UserError("%s 不是数字" % name)
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise UserError("%s 超出范围" % name)
    return v


def integer(v, name, lo, hi):
    if number(v, name, lo, hi) != int(v):
        raise UserError("%s 要填整数" % name)
    return int(v)


def graph_name(v):
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z]\w*", v, re.A):
        raise UserError("Graph 窗口名无效：%r" % (v,))
    return v


def column_spec(v):
    v = v.strip() if isinstance(v, str) else ""
    if not re.fullmatch(r"\[\w+\][\w \-]+!\w+", v):
        raise UserError("列地址要写成 [Book1]Sheet1!A 这样")
    return v


def export_dir(v):
    v = os.path.expandvars(os.path.expanduser(v.strip())) if isinstance(v, str) else ""
    # 引号会截断路径，% 和 $ 会被 LabTalk 当成替换符
    if re.search(r'["%$;\r\n]', v):
        raise UserError('输出目录里不能有 " % $ ; 这些符号')
    if not os.path.isabs(v) or not os.path.isdir(v):
        raise UserError("输出目录不存在：%s" % v)
    return v.replace("\\", "/").rstrip("/") + "/"


# ======================================================================
#  Origin
# ======================================================================
def running_instances():
    """当前有几个 Origin 进程；数不出来返回 -1。"""
    try:
        import subprocess
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                             timeout=10, startupinfo=si).stdout.decode("ascii", "replace")
        return sum(1 for ln in out.splitlines() if re.match(r'"origin[^"]*\.exe"', ln, re.I))
    except Exception:
        return -1


def dispatch():
    try:
        # 必须强制 late binding：一旦本机生成过 Origin 的 gen_py 类型库缓存，
        # 普通 Dispatch 会返回早绑定对象，Layers(i).DataPlots 会消失。
        import win32com.client.dynamic as dyn
    except ImportError:
        raise UserError("没装 pywin32：在命令行运行 pip install pywin32，再重新打开助手")
    last = None
    for progid in ("Origin.ApplicationSI", "Origin.Application"):
        try:
            return dyn.Dispatch(progid)
        except Exception as e:
            last = e
    raise UserError("连不上 Origin：%s" % last)


class Origin:
    """所有方法都只在主线程里调用（COM 对象不能跨线程用）。"""

    def __init__(self):
        self.app = None
        self.notes = []
        self.undo_stack = []

    # -- 连接 ----------------------------------------------------------
    def connect(self):
        if self.app is not None:
            return
        n = running_instances()
        if n == 0:                      # 这时去连会凭空拉起一个空实例
            raise UserError("没检测到运行中的 Origin，请先打开 Origin 和项目")
        self.app = dispatch()
        if n > 1:
            self.notes.append("检测到 %d 个 Origin 进程，只能连到其中注册的那一个；要换实例，请只留想连的那个" % n)

    def release(self):
        if self.app is not None:
            self.app = None
            gc.collect()

    def _failed(self, e):
        if _is_com_gone(e):
            self.release()
            raise UserError("与 Origin 的连接断了，请确认 Origin 还开着再试一次")

    # -- 基本操作 ------------------------------------------------------
    def execute(self, lt):
        try:
            return self.app.Execute(lt) is not False
        except Exception as e:
            self._failed(e)
            return False

    def ltvar(self, name):
        try:
            return float(self.app.LTVar(name))
        except Exception as e:
            self._failed(e)
            return None

    def ltstr(self, name):
        try:
            return str(self.app.LTStr(name))
        except Exception as e:
            self._failed(e)
            return ""

    def read_expr(self, lt):
        """执行把结果放进 _pv 的语句再读回；读不到时变量保持原值，所以先塞哨兵。"""
        self.execute("_pv = %.10g;" % _SENTINEL)
        if not self.execute(lt):
            return None
        v = self.ltvar("_pv")
        # LTVar 回来的精度有限，哨兵用容差判断；Origin 的缺失值是 -1.23e-300
        if v is None or not math.isfinite(v) or abs(v - _SENTINEL) < 1000 or (v and abs(v) < 1e-290):
            return None
        return v

    # -- 查询 ----------------------------------------------------------
    def plot_names(self, graph, layer):
        """按绘图顺序返回该图层每条曲线的数据集名，例如 ['Book1_B', 'Book1_C']。"""
        try:
            dps = self.app.GraphPages(graph).Layers(layer - 1).DataPlots
            return [str(dps(i).Name) for i in range(dps.Count)]
        except Exception as e:
            self._failed(e)
        # 退路：%C 在 doc -e DP 里是逐条更新的（只有 $() 不是），可以用来收集名字
        if not self.execute('win -a %s; page.active = %d; string _nm$ = ""; doc -e DP { _nm$ = _nm$ + "%%C "; }'
                            % (graph, layer)):
            return []
        return self.ltstr("_nm$").split()

    def graphs(self):
        out = []
        try:
            pages = self.app.GraphPages
            for i in range(pages.Count):
                gp = pages(i)
                name = str(gp.Name)
                try:
                    title = str(gp.LongName)
                except Exception:
                    title = ""
                layers = [len(self.plot_names(name, k + 1)) for k in range(int(gp.Layers.Count))]
                out.append({"name": name, "title": title, "layers": layers})
        except UserError:
            raise
        except Exception as e:
            self._failed(e)
            raise UserError("读取 Graph 列表失败：%s" % e)
        return out

    def read_prop(self, graph, layer, prop):
        self.execute("win -a %s; page.active = %d;" % (graph, layer))
        return self.read_expr("_pv = %s;" % prop)

    def read_plot(self, name, opt):
        return self.read_expr("get %s %s _pv;" % (name, opt))

    # ==================================================================
    #  网页能调用的操作
    # ==================================================================
    def op_status(self, a):
        self.execute("_pn$ = %G;")
        project = self.ltstr("_pn$")
        try:
            active = str(self.app.ActivePage.Name)
        except Exception:
            active = ""
        return {"project": project, "active": active, "graphs": self.graphs(), "undo": len(self.undo_stack),
                "props": [[prop, label, group, on] for prop, label, group, _, on in FORMAT_PROPS],
                "home": os.path.join(os.path.expanduser("~"), "Desktop")}

    def op_column(self, a):
        spec, n = column_spec(a.get("spec")), integer(a.get("n"), "个数", 1, 2000)
        if not self.execute("range _rv = %s;" % spec):
            raise UserError("Origin 里找不到这一列：%s" % spec)
        vals = [self.read_expr("_pv = _rv[%d];" % k) for k in range(1, n + 1)]
        while vals and vals[-1] is None:
            vals.pop()
        if None in vals:
            raise UserError("第 %d 行是空的或不是数字" % (vals.index(None) + 1))
        if not vals:
            raise UserError("这一列没有数值：%s" % spec)
        return {"values": vals}

    def op_color(self, a):
        """layers: {"1": [[r,g,b], ...]}，每条曲线一个颜色。"""
        graph = graph_name(a.get("graph"))
        opts = []                       # (LabTalk 选项, 值)；None 表示用曲线自己的颜色
        if a.get("line"):
            opts.append(("-c", None))
        if a.get("fill"):
            opts.append(("-cf", None))
        if a.get("width") is not None:  # -w 的单位是 1/500 pt
            opts.append(("-w", int(round(number(a["width"], "线宽", 0, 100) * 500))))
        if a.get("style") is not None:  # 线型是 -d（0 = 实线）；-l 管的是连线方式
            opts.append(("-d", integer(a["style"], "线型", 0, 20)))
        if a.get("size") is not None:
            opts.append(("-z", number(a["size"], "符号大小", 0, 200)))
        if a.get("shape") is not None:
            opts.append(("-k", integer(a["shape"], "符号形状", 0, 100)))
        if not opts:
            raise UserError("没有勾选要写入的属性")

        plan = []                       # (图层, 曲线名, 选项, 目标值)
        layers = a.get("layers")
        if not isinstance(layers, dict) or not layers:
            raise UserError("没有选图层")
        for key, colors in layers.items():
            layer = integer(int(key) if str(key).isdigit() else None, "图层", 1, 1000)
            names = self.plot_names(graph, layer)
            if len(names) != len(colors):
                raise UserError("%s 图层 %d 现在有 %d 条曲线，和网页上看到的不一样，请点“重新读取”" % (graph, layer, len(names)))
            for nm, rgb in zip(names, colors):
                r, g, b = (integer(c, "颜色", 0, 255) for c in rgb)
                color = 0x1000000 + r + (g << 8) + (b << 16)
                plan += [(layer, nm, opt, color if val is None else val) for opt, val in opts]

        old = []
        active = None
        for layer, nm, opt, _ in plan:
            if layer != active:
                self.execute("win -a %s; page.active = %d;" % (graph, layer))
                active = layer
            old.append((layer, nm, opt, self.read_plot(nm, opt)))
        ok = self._write_plots(graph, plan)
        known = [x for x in old if x[3] is not None]
        if known:
            self.undo_stack = (self.undo_stack + [(graph, known)])[-10:]
        if len(known) < len(old):
            self.notes.append("有 %d 项读不回原来的值，撤销时不会恢复" % (len(old) - len(known)))

        # 读回自检：能立刻发现分组覆盖之类的问题
        bad = []
        active = None
        for layer, nm, opt, want in plan:
            if opt != "-c":
                continue
            if layer != active:
                self.execute("win -a %s; page.active = %d;" % (graph, layer))
                active = layer
            if self.read_plot(nm, opt) != want:
                bad.append(nm)
        return {"ok": ok, "curves": len({(p[0], p[1]) for p in plan}), "checked": bool(a.get("line")),
                "bad": bad, "undo": len(self.undo_stack)}

    def _write_plots(self, graph, items):
        # 平铺成一条曲线一条语句。不能用 doc -e DP 循环：LabTalk 解析循环块时就把 $() 替换完了，
        # 每条曲线会拿到同一个值
        lines, active = ["win -a %s;" % graph], None
        for layer, nm, opt, val in items:
            if layer != active:
                lines.append("page.active = %d;" % layer)
                active = layer
            lines.append("set %s %s %.10g;" % (nm, opt, val))
        lines.append("doc -uw;")
        return self.execute("\n".join(lines))

    def op_undo(self, a):
        if not self.undo_stack:
            raise UserError("没有可以撤销的上色")
        graph, items = self.undo_stack[-1]
        ok = self._write_plots(graph, items)
        self.undo_stack.pop()
        return {"ok": ok, "graph": graph, "undo": len(self.undo_stack)}

    def op_preset_read(self, a):
        graph, layer = graph_name(a.get("graph")), integer(a.get("layer"), "图层", 1, 1000)
        return {"values": {p[0]: self.read_prop(graph, layer, p[0]) for p in FORMAT_PROPS},
                "px_per_mm": screen_px_per_mm()}

    def op_preset_write(self, a):
        """targets: [[graph, layer], ...]；px_per_mm 给出时按当前屏幕校正页面分辨率。"""
        given = a.get("values")
        if not isinstance(given, dict) or not given:
            raise UserError("没有勾选任何设定项")
        # 按表序写：layer.unit 要在几何量之前，page.resX/resY 要在 page.width/height 之后
        vals = {p[0]: float(number(given[p[0]], p[1])) for p in FORMAT_PROPS if p[0] in given}
        if a.get("px_per_mm") is not None:
            self._screen_fix(vals, number(a["px_per_mm"], "参考屏幕", 0.1, 1000))
        targets = [(graph_name(g), integer(k, "图层", 1, 1000)) for g, k in a.get("targets") or []]
        if not targets:
            raise UserError("没有选目标 Graph")
        res = []
        for graph, layer in targets:
            bad = []
            for prop, val in vals.items():
                self.execute("win -a %s; page.active = %d; %s = %.10g;" % (graph, layer, prop, val))
                back = self.read_prop(graph, layer, prop)
                # 页面像素和字号 Origin 会取整，其余按相对误差核对
                tol = 0.51 if re.match(r"page\.|.*(\.pt|\.fsize)$", prop) else max(1e-6, abs(val) * 0.02)
                if back is None or abs(back - val) > tol:
                    bad.append({"prop": prop, "want": val, "got": back})
            self.execute("win -a %s; doc -uw;" % graph)
            res.append({"graph": graph, "layer": layer, "n": len(vals), "bad": bad})
        return {"results": res}

    def _screen_fix(self, vals, ref):
        """粘贴像素数 ∝ 页面物理尺寸 × 屏幕 px/mm，而页面物理尺寸 = width/resX，所以把 resX 同比例
        放大正好抵消屏幕的影响。字号、线宽是 pt，不随页面缩，要同步除回去。"""
        cur = screen_px_per_mm()
        if not cur:
            self.notes.append("读不到当前屏幕参数，跳过了屏幕校正")
            return
        k = cur / ref
        if abs(k - 1) < 1e-6:
            self.notes.append("当前屏幕和预设来源相同，不用校正")
            return
        for p in ("page.resX", "page.resY"):
            if p in vals:
                vals[p] *= k
        for p in PT_SCALED_PROPS:
            if p in vals:
                vals[p] /= k
        self.notes.append("屏幕校正：页面分辨率 ×%.4f，字号和轴线 ÷%.4f" % (k, k))
        missing = [p for p in ("page.resX", "page.resY") + PT_SCALED_PROPS if p not in vals]
        if missing:
            self.notes.append("这些没勾选，不会跟着校正，比例会对不上：" + ", ".join(missing))

    def op_inspect(self, a):
        """各 Graph 的页面物理尺寸，以及一个图里各文字对象的字号。"""
        graph, layer = graph_name(a.get("graph")), integer(a.get("layer"), "图层", 1, 1000)
        pages = []
        for g in self.graphs():
            w, h, rx, ry = (self.read_prop(g["name"], 1, p)
                            for p in ("page.width", "page.height", "page.resX", "page.resY"))
            if w and h and rx and ry:
                pages.append({"graph": g["name"], "w": w, "h": h, "dpi": rx,
                              "mm": [w / rx * 25.4, h / ry * 25.4]})
        texts = []
        for obj, label in (("xb", "X 轴标题(下)"), ("xt", "X 轴标题(上)"), ("yl", "Y 轴标题(左)"),
                           ("yr", "Y 轴标题(右)"), ("legend", "图例")):
            size = self.read_prop(graph, layer, obj + ".fsize")
            self.execute('string _tx$ = "";')
            self.execute("_tx$ = %s.text$;" % obj)
            texts.append({"label": label, "size": size, "text": self.ltstr("_tx$")[:80]})
        for prop, label in (("layer.x.label.pt", "X 刻度数字"), ("layer.y.label.pt", "Y 刻度数字")):
            texts.append({"label": label, "size": self.read_prop(graph, layer, prop), "text": ""})
        return {"pages": pages, "texts": texts}

    def op_export(self, a):
        """整页模式（tr.Margin:=2）导出：尺寸只由页面决定，和图里画了什么无关。"""
        folder = export_dir(a.get("dir"))
        typ = a.get("type")
        if typ not in ("png", "tif", "jpg", "emf", "pdf", "eps"):
            raise UserError("不支持的格式")
        width = integer(a.get("width"), "宽度", 0, 20000)
        graphs = [graph_name(g) for g in a.get("graphs") or []]
        opt = "tr.Margin:=2" + (" tr1.Unit:=2 tr1.Width:=%d" % width if width else "")
        done, bad = [], []
        for g in graphs:
            ok = self.execute('win -a %s; doc -uw; expGraph type:=%s path:="%s" filename:="%s" overwrite:=replace %s;'
                              % (g, typ, folder, g, opt))
            (done if ok else bad).append(g)
        return {"done": done, "bad": bad, "dir": folder}


# ======================================================================
#  HTTP：网络线程只收发，COM 操作排队交给主线程
# ======================================================================
JOBS = queue.Queue()


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def allowed(self):
        host = self.headers.get("Host", "")
        return self.headers.get("Origin", "") in ALLOWED and host in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def reply(self, code, obj=None):
        data = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        if self.allowed():
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.reply(204 if self.allowed() else 403)

    def do_POST(self):
        if not self.allowed():
            print("拒绝了来自 %s 的请求（要放行就用 --allow 加上这个网址）" % ascii(self.headers.get("Origin")))
            return self.reply(403, {"error": "这个网址不在允许列表里"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BODY:
                raise ValueError
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            op = getattr(Origin, "op_" + req["op"])
        except Exception:
            return self.reply(400, {"error": "看不懂的请求，助手可能要更新"})
        box, done = {}, threading.Event()
        JOBS.put((op, req, box, done))
        done.wait()
        self.reply(200, box)

    def log_message(self, *a):
        pass


def run_job(org, op, req):
    org.notes = []
    try:
        org.connect()
        res = op(org, req)
    except UserError as e:
        res = {"error": str(e)}
    except Exception as e:
        res = {"error": "助手出错：%s: %s" % (type(e).__name__, e)}
    res["notes"] = org.notes
    res["version"] = VERSION
    print(time.strftime("%H:%M:%S"), req["op"], res.get("error") or "完成")
    return res


def main():
    global PORT
    if hasattr(sys.stdout, "reconfigure"):      # 控制台编码显示不了中文时不要因此崩溃
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="DataPro 的 Origin 助手")
    ap.add_argument("--allow", action="append", default=[], metavar="网址", help="另外允许的网页地址")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    PORT = args.port
    ALLOWED.update(re.sub(r"^(https?://[^/]+).*", r"\1", u).lower() for u in args.allow)
    ThreadingHTTPServer.allow_reuse_address = sys.platform != "win32"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        sys.exit("端口 %d 打不开（助手是不是已经开着了？）：%s" % (PORT, e))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Origin 助手已启动，回到 DataPro 网页点“Origin”。这个窗口保持打开，Ctrl+C 退出。")
    org, last = Origin(), time.monotonic()
    try:
        while True:
            try:
                op, req, box, done = JOBS.get(timeout=0.5)
            except queue.Empty:
                if time.monotonic() - last > IDLE_RELEASE:
                    org.release()
                continue
            box.update(run_job(org, op, req))
            done.set()
            last = time.monotonic()
    except KeyboardInterrupt:
        pass
    finally:
        org.release()


if __name__ == "__main__":
    main()
