"""语音端点（voice 纯增量模块，不改动任何既有流程）：
- POST /api/voice/transcribe：浏览器录音（webm/mp4/ogg 皆可）→ faster-whisper small 服务端识别
- POST /api/voice/speak：文本 → Edge TTS 合成 mp3（失败 503，前端自动切浏览器自带语音）

资源口径（2核2GB 服务器实测）：small/int8 识别 6.6s 中文音频约 1.4s、模型常驻约 466MB，
空闲 10 分钟自动卸载释放内存；识别用线程锁串行，同一时间只有一个模型实例。
（medium 约 1.5GB 内存装不下，本地已在 small 到顶；方言需云端 ASR，客户选择不接。）
"""
from __future__ import annotations

import asyncio
import gc
import io
import logging
import os
import re
import threading
import time

# 模型下载走国内镜像（诊断实测 huggingface.co 直连在服务进程里校验会失败）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")  # 服务无 HF 账号，跳过 token 文件读取
# 模型缓存指到部署目录内的共享缓存（服务用户 aiexcel 读不到 /root 缓存、其 home 也不可写；
# 已在部署时把 base 模型预置到该目录并 chown 给服务用户）。目录不存在（如本地开发）时不设，
# 走 huggingface_hub 默认位置 + 镜像在线下载。
if os.path.isdir("/opt/ai-excel-service/.hf_cache"):
    os.environ.setdefault("HF_HOME", "/opt/ai-excel-service/.hf_cache")

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import Response

from ..auth import current_user
from ..helpers import fail, ok

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/voice", tags=["voice"])

MAX_UPLOAD = 8 * 1024 * 1024   # 录音文件上限 8MB
MAX_DURATION = 300              # 单次录音最长 5 分钟（秒）
IDLE_UNLOAD = 600               # 空闲 10 分钟后卸载模型释放内存
TTS_LIMIT = 2000                # 单次朗读文本上限（字）
TTS_TIMEOUT = 15                # Edge TTS 合成超时（秒）
TTS_VOICE = "zh-CN-XiaoxiaoNeural"
TTS_VOICES = (TTS_VOICE, "zh-CN-YunxiNeural", "zh-CN-YunyangNeural")

# 简体提示词：whisper 不加会输出繁体；顺带把数字引导成阿拉伯数字（实测必加）。
# 行业词表放在同一个句号内——模型复读提示词时会被 _PROMPT_LEAK 整句滤掉；
# 记账场景的同音字（记仗/乱计/收之）靠这些词把解码往正确词形上拉（零成本提准确率）。
_STT_PROMPT = (
    "以下是普通话的简体中文句子，数字用阿拉伯数字，常见词有记账、乱记、账本、收支、"
    "收入、支出、备注、日期、事项、金额、买菜、打车、缴费、工资、汇总、排名、筛选、"
    "代理商、客户、交易、表格、Excel。"
)

# 幻觉过滤：短音频/静音段 whisper 会把 initial_prompt 原样“复读”当识别结果
# （线上实锤：用户消息落库成「以下是普通话的简体中文句。」→ AI 才回“用普通话交流”）。
# 命中提示词特征的句子整句丢弃；过滤后为空按“没听清”处理，绝不送给 AI。
_PROMPT_LEAK = re.compile(r"[^。！？!?]*普通话的简体中文[^。！？!?]*[。！？!?]?")
VAD_RETRY_MAX = 8   # 短于此秒数且 VAD 结果为空时，关 VAD 复识别一次（防“你好”被整段滤掉）

_run_lock = threading.Lock()          # 串行化识别：控内存、控并发
_model = None                         # 懒加载的 faster-whisper 模型
_model_touched = 0.0                  # 最近一次使用时间（空闲卸载判据）
_unload_timer: threading.Timer | None = None


def _ensure_av_compat():
    """PyAV 19 的 av.open 移除了 metadata_errors 参数，faster-whisper 1.2.1 仍会传入
    → 导入/调用前给 av.open 包一层剥离该参数（一次性，幂等）。"""
    import av

    if getattr(av.open, "_fw_compat", False):
        return
    orig = av.open

    def open_compat(file, mode=None, **kw):
        kw.pop("metadata_errors", None)  # PyAV 19 不认识 → 去掉，无副作用
        return orig(file, mode=mode, **kw)

    open_compat._fw_compat = True
    av.open = open_compat


def _unload_model():
    """空闲卸载（timer 线程）：拿锁等待正在识别的请求结束；期间有新使用则放弃卸载。"""
    global _model, _unload_timer
    with _run_lock:
        if time.time() - _model_touched < IDLE_UNLOAD:
            return  # 期间又有新请求 → 不卸
        if _model is not None:
            _model = None
            gc.collect()
            log.info("STT 模型空闲 %ds 已卸载释放内存", IDLE_UNLOAD)
        _unload_timer = None


def _get_model():
    """懒加载 + 使用续期 + 空闲卸载定时器。调用方必须已持有 _run_lock。"""
    global _model, _model_touched, _unload_timer
    if _model is None:
        _ensure_av_compat()
        from faster_whisper import WhisperModel

        t0 = time.time()
        try:
            # 优先本地缓存（模型已随首次识别/部署下载好，零网络、零外部依赖）
            # small（约466MB int8）：中文识别比 base 准；int8+beam1+VAD 保速度
            _model = WhisperModel("small", device="cpu", compute_type="int8",
                                  cpu_threads=2, local_files_only=True)
        except Exception:  # noqa: BLE001 缓存缺失（全新环境）→ 走 hf-mirror 下载
            log.warning("STT 本地模型缓存不可用，改走镜像在线下载", exc_info=True)
            _model = WhisperModel("small", device="cpu", compute_type="int8",
                                  cpu_threads=2)
        log.info("STT 模型加载完成 %.1fs", time.time() - t0)
    _model_touched = time.time()
    if _unload_timer is not None:
        _unload_timer.cancel()
    _unload_timer = threading.Timer(IDLE_UNLOAD, _unload_model)
    _unload_timer.daemon = True
    _unload_timer.start()
    return _model


def _recognize(model, audio, vad: bool) -> str:
    """识别一段音频并滤掉提示词复读幻觉。vad=False 用于短音频空结果的兜底重识别。"""
    segments, _info = model.transcribe(
        audio, language="zh", beam_size=1, vad_filter=vad,
        initial_prompt=_STT_PROMPT,
        condition_on_previous_text=False,  # 不拿上一段结果续赌：少重复幻觉、也略快
    )
    text = "".join(s.text for s in segments).strip()
    text = _PROMPT_LEAK.sub("", text).strip(" \t。！？，,")
    return text


@router.post("/transcribe")
def transcribe(file: UploadFile = File(...), user: dict = Depends(current_user)):
    """录音转文字：multipart 字段 file（浏览器 MediaRecorder 产物）。返回 {text}。"""
    if not _run_lock.acquire(timeout=30):
        return fail("BUSY", "识别服务繁忙，请稍后再试", status=503)
    try:
        data = file.file.read(MAX_UPLOAD + 1)
        if not data:
            return fail("VALIDATION_ERROR", "没有收到录音内容", status=422)
        if len(data) > MAX_UPLOAD:
            return fail("AUDIO_TOO_LONG", "录音太长了，请分段说（上限 8MB）", status=422)

        _ensure_av_compat()
        from faster_whisper.audio import decode_audio

        audio = decode_audio(io.BytesIO(data))
        if audio is None or len(audio) == 0:
            return fail("NO_AUDIO", "没有录到声音，请再试一次", status=422)
        duration = len(audio) / 16000.0
        if duration > MAX_DURATION:
            return fail("AUDIO_TOO_LONG", "单次录音最长 5 分钟", status=422)

        t0 = time.time()
        model = _get_model()
        text = _recognize(model, audio, vad=True)
        if not text and duration <= VAD_RETRY_MAX:
            # 短促语音（如“你好”）常被 VAD 整段滤掉：线上实测 0.9~1.4s 录音识别 0.01s 出字 0。
            # 关掉 VAD 再识别一次（含幻觉过滤），拿不到就按“没听清”返回。
            text = _recognize(model, audio, vad=False)
            log.info("STT uid=%s 短音频(%.1fs) VAD 结果为空 → 关 VAD 重试出字 %d",
                     user["id"], duration, len(text))
        log.info("STT uid=%s 录音 %.1fs → 识别 %.2fs 出字 %d",
                 user["id"], duration, time.time() - t0, len(text))
        if not text:
            return ok({"text": ""})  # 空结果前端会提示「没听清」，不算错误
        return ok({"text": text})
    except Exception:  # noqa: BLE001 语音失败绝不 500 破坏页面，统一结构化错误
        log.error("STT 识别失败 uid=%s", user["id"], exc_info=True)
        return fail("STT_FAILED", "识别失败，请重试一次", status=500)
    finally:
        _run_lock.release()


@router.post("/speak")
async def speak(payload: dict | None, user: dict = Depends(current_user)):
    """文本转语音：Edge TTS 合成 mp3 原始字节（audio/mpeg）。失败返回 503 JSON，
    前端捕获后自动切换浏览器自带 speechSynthesis 兜底。"""
    text = str((payload or {}).get("text", "")).replace("\n", " ").strip()
    if not text:
        return fail("VALIDATION_ERROR", "没有可朗读的内容", status=422)
    text = text[:TTS_LIMIT]
    voice = str((payload or {}).get("voice") or TTS_VOICE)
    if voice not in TTS_VOICES:
        voice = TTS_VOICE

    import edge_tts

    try:
        comm = edge_tts.Communicate(text, voice)
        buf = bytearray()
        async with asyncio.timeout(TTS_TIMEOUT):
            async for chunk in comm.stream():
                if chunk.get("type") == "audio" and chunk.get("data"):
                    buf.extend(chunk["data"])
    except TimeoutError:
        log.warning("Edge TTS 超时(%.0fs) uid=%s", TTS_TIMEOUT, user["id"])
        return fail("TTS_TIMEOUT", "语音合成超时", status=503)
    except Exception:  # noqa: BLE001 网络/服务异常 → 503 让前端走兜底
        log.error("Edge TTS 失败 uid=%s", user["id"], exc_info=True)
        return fail("TTS_FAILED", "语音合成失败", status=503)
    if not buf:
        return fail("TTS_EMPTY", "语音合成失败", status=503)
    return Response(content=bytes(buf), media_type="audio/mpeg")
