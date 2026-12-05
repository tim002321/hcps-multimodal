# -*- coding: utf-8 -*-
"""核心流程：一帧 → 人脸 → 眼框 → 瞳孔 → 眨眼。与输入源无关。"""
from __future__ import annotations

import cv2
import numpy as np

from .blink import BlinkDetector
from .eye_roi import eye_boxes
from .metrics import EyeMetrics
from .pupil import detect as detect_pupil
from .iris_pupil import IrisTracker, iris_mm
from .scrfd import Scrfd
from .yawn import MouthClassifier, YawnDetector, mouth_geometry


class EyePipeline:
    def __init__(self, params, *, full_frame_iris=False):
        self.p = params
        # full_frame_iris：不做 SCRFD 人脸检测，直接对整帧跑 FaceMesh。
        # 供主程序「疲劳监控」这类只送 ROI/全帧画面的场景复用，独立工具不走这条。
        self.detector = None if full_frame_iris else Scrfd(
            params.detect.face_model, conf=params.detect.face_conf,
            providers=params.detect.providers)
        self.blink = BlinkDetector(min_duration_ms=params.blink.min_duration_ms,
                                   max_duration_ms=params.blink.max_duration_ms,
                                   merge_gap_ms=params.blink.merge_gap_ms)
        self.metrics = EyeMetrics(closed_ratio=params.blink.close_ratio)
        self._last_center = {'eye_a': None, 'eye_b': None}
        self._last_face = None
        self._last_d = {'eye_a': None, 'eye_b': None}
        self._missing_run = 0
        self._closed_run = 0
        self._master = None          # 锁定的主眼（左右）
        self._master_miss = 0
        self._w_hist = []            # 眼框宽历史，用于把直径折算到统一的尺度
        self._d_hist = []            # 最近几帧的直径，做 5 点中值去单帧尖峰
        self._open_hist = []         # 眼睑开合比历史，用来估"本人睁眼基线"
        self._open_recent = []       # 最近 3 帧，做中值滤掉单帧跳变
        self._eyes_closed = False    # 带迟滞的闭眼状态
        self._n = 0
        self.detect_interval = max(1, int(getattr(params.detect, 'interval', 2)))
        # 虹膜锚定法：能用就优先用（阈值法只在退路里）
        self.iris = None
        if getattr(params.detect, 'use_iris', True):
            self.iris = IrisTracker(static=False).load()
            if not self.iris.available:
                if full_frame_iris:
                    raise RuntimeError(
                        '摄像头瞳孔分析需要 MediaPipe FaceMesh：{}'.format(self.iris.error))
                print('[眼动] 虹膜模型不可用，退回阈值法：{}'.format(self.iris.error[:120]),
                      flush=True)
                self.iris = None

        # 打哈欠：复用同一帧和同一张脸框，不额外跑人脸检测
        self.yawn = None
        self._yawn_detector = None
        self._yawn_snap = None
        self._yawn_mar = 0.0
        self._last_yawn_t = -1e9
        if getattr(params.yawn, 'enabled', True):
            try:
                self._yawn_detector = YawnDetector(params.yawn)
                self.yawn = MouthClassifier(params.yawn.model_path,
                                            providers=params.yawn.providers).load()
                print('[眼动] 哈欠模型已加载（{}）'.format(self.yawn.engine), flush=True)
            except Exception as exc:                        # noqa: BLE001
                self.yawn = None
                self._yawn_detector = None
                print('[眼动] 哈欠模型不可用，只做眼动：{}'.format(str(exc)[:140]),
                      flush=True)

    def reset(self):
        """清掉一场采集的累计状态，供复用同一个实例再跑一场。

        检测器（SCRFD）和虹膜（FaceMesh）是重对象，销毁重建会让 onnxruntime
        与 CUDA 反复建线程池——实测每重建一次进程线程 +16、内存 +17 MB，
        而 gc 只回收得掉 7 个线程，反复启停采集会一路涨上去。
        这里只重建轻量的状态机，模型对象原地留着。
        """
        params = self.p
        self.blink = BlinkDetector(min_duration_ms=params.blink.min_duration_ms,
                                   max_duration_ms=params.blink.max_duration_ms,
                                   merge_gap_ms=params.blink.merge_gap_ms)
        self.metrics = EyeMetrics(closed_ratio=params.blink.close_ratio)
        self._last_center = {'eye_a': None, 'eye_b': None}
        self._last_face = None
        self._last_d = {'eye_a': None, 'eye_b': None}
        self._missing_run = 0
        self._closed_run = 0
        self._master = None
        self._master_miss = 0
        self._w_hist = []
        self._d_hist = []
        self._open_hist = []
        self._open_recent = []
        self._eyes_closed = False
        self._n = 0
        # 哈欠状态机同理：模型留着，判定状态清零
        self._yawn_snap = None
        self._yawn_mar = 0.0
        self._last_yawn_t = -1e9
        if self._yawn_detector is not None:
            try:
                self._yawn_detector = YawnDetector(params.yawn)
            except Exception:                             # noqa: BLE001
                pass
        # 虹膜跟踪器的平滑历史也要清，否则新一场的瞳孔从上一场的值开始收敛
        iris = self.iris
        if iris is not None and hasattr(iris, 'reset'):
            try:
                iris.reset()
            except Exception:                             # noqa: BLE001
                pass

    def _finish_yawn(self, res, frame, face, t, landmarks=None):
        """在已有的脸框上顺带判一次哈欠（默认 0.15 秒一次）。

        中间帧直接沿用上次结论，不推进状态机：哈欠是 3~6 秒量级的慢事件，
        0.15 秒的时间粒度足够，而且能把 9.8 MB 模型的推理开销摊到 4~5 帧上。
        """
        if self.yawn is None or self._yawn_detector is None:
            res['yawn'] = None
            res['mouth_prob'] = float('nan')
            res['yawn_state'] = ''
            res['yawns'] = 0
            return res

        if face is None:
            if t - self._last_yawn_t >= self.p.yawn.interval:
                self._last_yawn_t = t
                self._yawn_snap = self._yawn_detector.update(t, None, visible=True)
            return self._attach_yawn(res)

        if t - self._last_yawn_t >= self.p.yawn.interval:
            self._last_yawn_t = t
            geom = mouth_geometry(landmarks, face['box'])
            self._yawn_mar = geom['mar']
            prob = None
            if geom['visible']:
                x1, y1, x2, y2 = [int(round(v)) for v in face['box']]
                x1 = max(0, x1); y1 = max(0, y1)
                x2 = min(frame.shape[1], x2); y2 = min(frame.shape[0], y2)
                crop = frame[y1:y2, x1:x2]
                if crop.size:
                    try:
                        prob = self.yawn.predict(crop)
                    except Exception:                   # noqa: BLE001 - 判不出来不代表要中断眼动
                        prob = None
            self._yawn_snap = self._yawn_detector.update(t, prob, visible=geom['visible'])
        return self._attach_yawn(res)

    def _attach_yawn(self, res):
        """把哈欠结论摊平成顶层字段，CSV 与界面直接用。"""
        snap = self._yawn_snap or {}
        res['yawn'] = self._yawn_snap
        res['mouth_prob'] = float(snap.get('prob', float('nan')))
        res['yawn_state'] = str(snap.get('state', ''))
        res['yawns'] = int(snap.get('count', 0))
        res['mouth_mar'] = self._yawn_mar
        return res

    def process(self, frame, t):
        """frame: 灰度或 BGR。返回结果字典（含供标注的几何信息）。"""
        res = {'face_ok': False, 'boxes': [], 'eyes': {}, 'closed': False,
               'd_mean': float('nan'), 'baseline': float('nan'),
               'delta_pct': float('nan'), 'bpm': float('nan'),
               'open_ratio': float('nan'), 'open_base': float('nan'),
               'blinks': self.blink.count, 'blink_event': None,
               'face_box': None, 'kps': None}

        self._n += 1
        # 人脸位置变化慢：每隔 interval 帧检测一次，中间帧复用上一次的结果，
        # 把 1080p 下 ~20 ms 的检测开销摊薄到两帧
        if self.detector is None:
            # full_frame_iris：没有 SCRFD，用 FaceMesh 自带的检测器跑整帧
            ir = self.iris.process(frame)
            if not ir.get('ok'):
                self.metrics.update(t, float('nan'), False)
                return self._finish_yawn(res, frame, None, t)
            points = ir['lm']
            box = (*points.min(axis=0), *points.max(axis=0))
            res.update(face_ok=True, face_box=box)
            return self._finish_yawn(self._finish_iris(res, ir, t), frame,
                                     {'box': box}, t, points)

        if self._last_face is None or self._n % self.detect_interval == 0:
            faces = self.detector.detect(frame)
            self._last_face = self.detector.largest(faces)
        face = self._last_face
        if face is None:
            self.metrics.update(t, float('nan'), False)
            return self._finish_yawn(res, frame, None, t)

        res['face_ok'] = True
        res['face_box'] = face['box']
        res['kps'] = face['kps']
        boxes = eye_boxes(face['kps'], frame.shape,
                          pad_w=self.p.detect.eye_pad_w,
                          pad_h=self.p.detect.eye_pad_h)
        res['boxes'] = boxes

        if self.iris is not None:
            ir = self.iris.process(frame, face['box'])
            if ir.get('ok'):
                res = self._finish_iris(res, ir, t)
                return self._finish_yawn(res, frame, face, t, ir.get('lm'))

        diameters, weights = [], []
        for box in boxes:
            x1, y1, x2, y2 = box.as_tuple()
            roi = frame[y1:y2, x1:x2]
            last = self._last_center.get(box.name) if self.p.pupil.use_last_center else None
            pr = detect_pupil(roi, self.p.pupil, last,
                              upscale=self.p.detect.upscale,
                              last_d=self._last_d.get(box.name),
                              ref_px=box.w)      # 尺度基准：4K 下的直径比 1080p 大 4 倍
            if pr['ok']:
                # 记住的是 ROI 局部坐标（下一帧比较也用这个坐标系），
                # 输出前再加回偏移 —— 两者混用会让跟踪判据全部失效
                self._last_center[box.name] = (pr['cx'], pr['cy'])
                self._last_d[box.name] = pr['d_px']
                pr['cx'] += x1
                pr['cy'] += y1
            res['eyes'][box.name] = pr
            res['eyes'][box.name]['roi'] = box.as_tuple()
            res['eyes'][box.name]['eye_w'] = box.w
            if pr['ok']:
                diameters.append(pr['d_px'])
                weights.append(max(pr['conf'], 1e-3))

        # 两眼瞳孔应当一样大（生理差异 <1 mm）。但两只眼受眼睑遮挡程度不同，
        # 阈值法给出的直径能差 30% 以上；如果按权重平均，某只眼一失效，
        # 输出就会在 40↔56 之间跳。所以固定用"分辨率更高那只眼"做主眼
        # （眼框更宽 = 离相机更近、透视变形更小），另一只只做一致性校验。
        d_mean = float('nan')
        found = False
        valid = [(name, v) for name, v in res['eyes'].items() if v['ok']]
        if valid:
            # 主眼一旦选定就锁住：两只眼量出的直径能差 20~30%（眼睑遮挡程度不同），
            # 按帧挑"更宽的那只"会让人脸微动时输出在两只眼的值之间来回跳。
            # 锁定的那只这一帧失效时，先用另一只顶着（不能输出空值），
            # 连续失效 3 帧才真正换主眼。
            eyes = res['eyes']
            locked = self._master
            if locked and eyes.get(locked, {}).get('ok'):
                self._master_miss = 0
                master_name = locked
            else:
                self._master_miss += 1
                valid.sort(key=lambda kv: kv[1].get('eye_w', 0), reverse=True)
                master_name = valid[0][0]
                if locked is None or self._master_miss >= 3 or locked not in eyes:
                    self._master = master_name
                    self._master_miss = 0
            master = eyes[master_name]
            others = [v['d_px'] for n, v in valid if n != master_name]
            d_master = master['d_px']
            if others and abs(np.mean(others) - d_master) <= 0.25 * d_master:
                # 两眼一致，平均一下更抗噪
                d_mean = float(np.mean([d_master] + others))
            else:
                d_mean = float(d_master)
            # 距离归一：人往前坐 20 cm，眼框和瞳孔都会按同比例变大，
            # 直接报像素值就会被当成"瞳孔放大"。用眼框宽做尺度基准，
            # 把直径折算到"眼框宽 = 历史中位数"的那个距离上，
            # 之后人怎么动，读数都只反映瞳孔本身的变化。
            eyw = float(master.get('eye_w') or 0)
            if eyw > 1:
                self._w_hist.append(eyw)
                if len(self._w_hist) > 300:
                    del self._w_hist[:-300]
                ref_w = float(np.median(self._w_hist))
                d_raw = d_mean
                d_mean = d_mean * ref_w / eyw
                res['d_raw'] = d_raw
                res['eye_w_ref'] = ref_w
            # 5 点中值：阈值法偶尔会漏进一点眼睑阴影，单帧读数会掉 30~50%。
            # 瞳孔是慢变量（几秒才动一次），中值滤波的 2 帧延迟（25fps 下 80 ms）
            # 对趋势分析没有影响，但能把尖峰去掉。
            self._d_hist.append(d_mean)
            if len(self._d_hist) > 5:
                del self._d_hist[:-5]
            res['d_raw'] = res.get('d_raw', d_mean)
            d_mean = float(np.median(self._d_hist))
            found = True
            res['master_eye'] = master_name

        self.metrics.update(t, d_mean, found)

        # 闭眼判定加两处保护，否则检测抖动会被当成眨眼：
        #   1. 瞳孔丢失要连续 3 帧才算闭眼（单帧丢失是噪声）
        #   2. 直径低于阈值要连续 2 帧（避免一帧跳变）
        self._missing_run = 0 if found else self._missing_run + 1
        shrink = found and np.isfinite(self.metrics.baseline) \
            and d_mean < self.p.blink.close_ratio * self.metrics.baseline
        self._closed_run = self._closed_run + 1 if shrink else 0
        closed = (self._missing_run >= 3) or (self._closed_run >= 2)
        self.metrics.note_closed(closed)

        ev = self.blink.update(t, closed)
        res.update(closed=closed, d_mean=d_mean, blink_event=ev,
                   blinks=self.blink.count,
                   baseline=self.metrics.baseline,
                   delta_pct=self.metrics.delta_pct(d_mean, found),
                   bpm=self.blink.rate_per_min(t))
        return self._finish_yawn(res, frame, face, t, None)


    # ------------------------------------------------------------ 虹膜锚定分支
    def _finish_iris(self, res, ir, t):
        """把 MediaPipe 的虹膜几何变成和阈值法一致的输出结构。

        关键区别：直径以 **毫米** 为单位（按虹膜 11.7 mm 折算），
        所以换个距离、换个分辨率，数值都不变，不用再做距离归一。
        """
        eyes = {}
        for side, e in ir['eyes'].items():
            ok = bool(e.get('pupil_ok'))
            d_mm = iris_mm(e['d_pupil'], e['d_iris']) if ok else float('nan')
            r = float(e['r_iris'])
            eyes[side] = {
                'ok': ok,
                'cx': float(e['cx']), 'cy': float(e['cy']),
                'd_px': float(e['d_pupil']),
                'd_iris': float(e['d_iris']),
                'ratio': float(e['ratio']),
                'open_ratio': float(e['open_ratio']),
                'd_mm': d_mm,
                'conf': float(e['conf']),
                'eye_w': float(e['eye_w']),
                'roi': (int(e['cx'] - r), int(e['cy'] - r),
                        int(e['cx'] + r), int(e['cy'] + r)),
                'source': 'iris',
            }
        res['eyes'] = eyes
        res['unit'] = 'mm'
        # 眼框改用虹膜几何来画：SCRFD 的 5 个点在 4K 下会偏低半个框高，
        # 画出来的框盖住眉毛和脸颊，看上去像"框错了眼"
        from .eye_roi import EyeBox
        boxes = []
        order = sorted(eyes.items(), key=lambda kv: kv[1]['cx'])
        for name, (side, e) in enumerate(order):
            half_w = max(6.0, e['d_iris'] * 0.95)
            half_h = max(4.0, e['d_iris'] * 0.55)
            boxes.append(EyeBox(name='eye_a' if name == 0 else 'eye_b',
                                x1=int(e['cx'] - half_w), y1=int(e['cy'] - half_h),
                                x2=int(e['cx'] + half_w), y2=int(e['cy'] + half_h)))
        if boxes:
            res['boxes'] = boxes
        res['iris_latency_ms'] = ir.get('latency_ms', 0.0)

        valid = [(n, v) for n, v in eyes.items() if v['ok']]
        d_mean = float('nan')
        found = False
        if valid:
            eyes_ = eyes
            locked = self._master
            if locked and eyes_.get(locked, {}).get('ok'):
                self._master_miss = 0
                master_name = locked
            else:
                self._master_miss += 1
                valid.sort(key=lambda kv: kv[1].get('d_iris', 0), reverse=True)
                master_name = valid[0][0]
                if locked is None or self._master_miss >= 3 or locked not in eyes_:
                    self._master = master_name
                    self._master_miss = 0
            d_mean = float(eyes[master_name]['d_mm'])
            others = [v['d_mm'] for n, v in valid if n != master_name]
            if others and abs(np.mean(others) - d_mean) <= 0.25 * max(d_mean, 1e-6):
                d_mean = float(np.mean([d_mean] + others))
            # 5 点中值：虹膜法已经很稳，这一层只用来抹掉偶发的边缘误判
            self._d_hist.append(d_mean)
            if len(self._d_hist) > 5:
                del self._d_hist[:-5]
            d_mean = float(np.median(self._d_hist))
            res['ratio_mean'] = float(np.median([v['ratio'] for v in eyes.values()
                                                 if v['ok']]))
            found = True
            res['master_eye'] = master_name
        res['d_mean'] = d_mean

        self.metrics.update(t, d_mean, found)

        # 闭眼判定改用**眼睑开合比**：瞳孔被眼皮盖住前，上下眼睑先合拢，
        # 这个信号比"瞳孔消失"早 30~60 ms，而且不会被眼影、睫毛骗到。
        # 闭眼判定：用"相对本人基线的眼睑开合比"，并加迟滞。
        # 之前的写法有两个致命问题：
        #   ① 要求连续 2 帧低于阈值才算闭眼，把 2 帧眨眼的第 1 帧吃掉了，
        #      30fps 下几乎每个眨眼都只剩 1 帧；
        #   ② 阈值写死 0.19，而这个人睁眼基线是 0.35，眨眼时并不一定掉到 0.19 以下。
        # 现在：低于 基线×0.55 立即进入闭眼，回到 基线×0.75 才算睁开，
        # 迟滞只防抖动，不再吞掉起始帧。
        opens = [v['open_ratio'] for v in eyes.values() if v.get('open_ratio') is not None]
        closed = False
        if opens:
            o = float(min(opens))
            # 3 点中值：关键点偶发跳变会让单帧掉到 0.0（下一帧又回到 0.3），
            # 这在生理上不可能——眼睑动不了那么快，直接当噪声抹掉
            self._open_recent.append(o)
            if len(self._open_recent) > 3:
                del self._open_recent[:-3]
            o = float(np.median(self._open_recent))
            self._open_hist.append(o)
            if len(self._open_hist) > 300:
                del self._open_hist[:-300]
            base = float(np.percentile(self._open_hist, 90))     # 本人睁眼基线
            # 暴露出去给界面/CSV：开合比是"上睑到下睑的距离 / 眼宽"，
            # 睁眼时 0.25~0.45（个体差异大），闭眼时趋近 0。
            # 报原始比值 + 本人基线，比单报百分比更好判断——
            # 0.12 到底是半闭还是快闭上，要看它相对自己的基线在哪。
            res['open_ratio'] = o
            res['open_base'] = base
            enter = float(getattr(self.p.blink, 'open_ratio_enter', 0.55)) * base
            leave = float(getattr(self.p.blink, 'open_ratio_exit', 0.75)) * base
            if self._eyes_closed:
                self._eyes_closed = o < leave
            else:
                self._eyes_closed = o < enter
            closed = self._eyes_closed
        # 瞳孔丢失（人脸侧转、出画）**不再算闭眼**：那是"测不到"，
        # 当成闭眼会凭空造出眨眼事件。只在连续丢失时把结果标成无效。
        self._missing_run = 0 if found else self._missing_run + 1
        if not opens:
            closed = self._eyes_closed          # 保持上一帧状态，不新增事件
        self.metrics.note_closed(closed)

        ev = self.blink.update(t, closed)
        res.update(closed=closed, blink_event=ev, blinks=self.blink.count,
                   baseline=self.metrics.baseline,
                   delta_pct=self.metrics.delta_pct(d_mean, found),
                   bpm=self.blink.rate_per_min(t))
        return res


def _interp(scale):
    """缩小倍数大时用 INTER_LINEAR：4K→960 用 INTER_AREA 要 18 ms，
    LINEAR 只要 4 ms，预览里看不出差别。"""
    return cv2.INTER_AREA if scale > 0.6 else cv2.INTER_LINEAR


def annotate(frame, res, hud_lines=(), size=None):
    """把结果画到 BGR 图上（灰度和彩色输入都支持）。

    size=(w,h) 时先缩放再画：1080p 彩色整图 copy 一次就是 6 MB，
    在预览里只需要 960x540 —— 先缩后画，界面帧率从 27 提到 50 以上。
    """
    if frame.ndim == 2:
        vis = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        sx = sy = 1.0
    else:
        sx = sy = 1.0
        vis = None
    if size is not None:
        tw, th = int(size[0]), int(size[1])
    else:
        tw, th = frame.shape[1], frame.shape[0]
    if vis is None:
        if (tw, th) == (frame.shape[1], frame.shape[0]):
            vis = frame.copy()
        else:
            sx = tw / float(frame.shape[1])
            sy = th / float(frame.shape[0])
            vis = cv2.resize(frame, (tw, th), interpolation=_interp(sx))
    elif (tw, th) != (frame.shape[1], frame.shape[0]):
        sx = tw / float(frame.shape[1])
        sy = th / float(frame.shape[0])
        vis = cv2.resize(vis, (tw, th), interpolation=_interp(sx))

    def pt(x, y):
        return (int(round(x * sx)), int(round(y * sy)))

    if res.get('face_box') is not None:
        x1, y1, x2, y2 = [float(v) for v in res['face_box']]
        cv2.rectangle(vis, pt(x1, y1), pt(x2, y2), (120, 120, 120), 1)
    for box in res.get('boxes', []):
        x1, y1, x2, y2 = [float(v) for v in box.as_tuple()]
        cv2.rectangle(vis, pt(x1, y1), pt(x2, y2), (60, 160, 220), 1)

    fs = max(0.32, 0.35 * sx)          # 字随画幅缩放，预览里才读得清
    for name, pr in res.get('eyes', {}).items():
        if pr['ok']:
            center = pt(pr['cx'], pr['cy'])
            r = int(round(pr['d_px'] / 2 * sx))
            cv2.ellipse(vis, center, (max(1, r), max(1, r)), 0, 0, 360, (60, 60, 230), 1)
            cv2.putText(vis, '%.1fpx' % pr['d_px'],
                        (center[0] + r + 3, center[1]),
                        cv2.FONT_HERSHEY_SIMPLEX, fs, (60, 60, 230), 1)
        else:
            x1, y1, x2, y2 = pr['roi']
            cv2.putText(vis, 'x', pt(x1 + 3, y1 + 12),
                        cv2.FONT_HERSHEY_SIMPLEX, fs * 1.3, (60, 60, 200), 1)

    # cv2.putText 只认 ASCII：中文会渲染成方块，HUD 一律用英文/数字
    scale = max(0.5, vis.shape[1] / 1280.0 * 0.8)
    thick = max(1, int(round(scale * 2)))
    step = int(round(26 * scale))
    y = step
    for line in hud_lines:
        line = ''.join(ch if ord(ch) < 128 else '?' for ch in str(line))
        cv2.putText(vis, line, (8, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (30, 30, 30), thick + 1, cv2.LINE_AA)
        cv2.putText(vis, line, (8, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (245, 245, 245), thick, cv2.LINE_AA)
        y += step
    return vis


def draw_hud(vis, lines, scale=None):
    """在（可能已缩小的）画面上写 HUD，字号按画面宽度自适应。

    和 annotate 分开，是因为预览要先缩小再写字，否则字会跟着缩一半。
    """
    if not lines:
        return vis
    scale = scale or max(0.5, vis.shape[1] / 1280.0 * 0.8)
    thick = max(1, int(round(scale * 2)))
    step = int(round(26 * scale))
    y = step
    for line in lines:
        line = ''.join(ch if ord(ch) < 128 else '?' for ch in str(line))
        cv2.putText(vis, line, (8, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (25, 25, 25), thick + 2, cv2.LINE_AA)
        cv2.putText(vis, line, (8, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (250, 250, 250), thick, cv2.LINE_AA)
        y += step
    return vis
