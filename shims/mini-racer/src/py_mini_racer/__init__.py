"""mini-racer shim on quickjs-ng (armv7, no V8): MiniRacer eval/call subset."""
from __future__ import annotations
import json
import threading
from json import JSONEncoder
from typing import Any
import quickjs

__all__ = ["MiniRacer", "StrictMiniRacer", "MiniRacerBaseException",
           "JSEvalException", "JSParseException", "JSTimeoutException",
           "JSPromiseError", "JSArrayIndexError", "JSKeyError",
           "JSOOMException", "JSTerminatedException", "JSValueError"]

class MiniRacerBaseException(Exception): pass
class JSEvalException(MiniRacerBaseException): pass
class JSParseException(JSEvalException): pass
class JSTimeoutException(JSEvalException, TimeoutError): pass
class JSPromiseError(MiniRacerBaseException): pass
class JSArrayIndexError(IndexError, MiniRacerBaseException): pass
class JSKeyError(JSEvalException, KeyError): pass
class JSOOMException(JSEvalException): pass
class JSTerminatedException(JSEvalException): pass
class JSValueError(JSEvalException, ValueError): pass

def _run(ctx, code):
    try:
        return ctx.eval(code)
    except quickjs.JSException as exc:
        msg = str(exc)
        if "SyntaxError" in msg or "syntax error" in msg.lower():
            raise JSParseException(msg) from exc
        raise JSEvalException(msg) from exc

class MiniRacer:
    """In-process QuickJS context; RLock-guarded (dreame holds its own too)."""
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ctx = quickjs.Context()
    def close(self, *a: Any) -> None:
        with self._lock:
            self._ctx = None
    def __enter__(self) -> MiniRacer: return self
    def __exit__(self, *a: Any) -> None: self.close()
    def __del__(self) -> None:
        try: self.close()
        except Exception: pass
    def eval(self, code: str, timeout=None, timeout_sec=None, max_memory=None) -> Any:
        with self._lock:
            assert self._ctx is not None, "MiniRacer is closed"
            return _run(self._ctx, code)
    def execute(self, expr: str, timeout_sec=None, max_memory=None,
                encoder: type[JSONEncoder] | None = None) -> Any:
        ret = self.eval(f"JSON.stringify((function(){{return ({expr})}})())")
        if not isinstance(ret, str):
            raise JSValueError(f"Unexpected return type {type(ret)}")
        return json.loads(ret)
    def call(self, expr: str, *args: Any, encoder: type[JSONEncoder] | None = None,
             timeout=None, timeout_sec=None, max_memory=None) -> Any:
        js_args = json.dumps(args, separators=(",", ":"), cls=encoder)
        return self.execute(f"{expr}.apply(this, {js_args})")

class StrictMiniRacer(MiniRacer):
    def __init__(self, *a: Any, **k: Any) -> None:
        raise NotImplementedError("StrictMiniRacer is not supported by the QuickJS shim")
