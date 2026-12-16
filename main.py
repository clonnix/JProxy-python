import asyncio
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
import random
import os
import json
import html
import time
import secrets

import httpx
from openai import AsyncOpenAI, OpenAIError
from fastapi import FastAPI, Request, Response, Header, HTTPException, Query
from fastapi.responses import StreamingResponse, HTMLResponse, RedirectResponse

app = FastAPI()

# One shared connection pool for every request. Building a new client per
# request costs CPU (SSL setup) and opens fresh connections every time,
# which is what made the proxy slow down under many parallel requests.
# No connection cap, so any number of requests can stream at once.
http_client = httpx.AsyncClient(
    limits=httpx.Limits(
        max_connections=None,
        max_keepalive_connections=100,
        keepalive_expiry=60,
    ),
    timeout=httpx.Timeout(connect=15.0, read=600.0, write=60.0, pool=None),
)

_clients: dict = {}

def get_client(base_url: str, key: str) -> AsyncOpenAI:
    cache_key = (base_url, key)
    client = _clients.get(cache_key)
    if client is None:
        if len(_clients) > 256:
            _clients.clear()
        client = AsyncOpenAI(
            base_url=base_url,
            api_key=key,
            max_retries=0,
            http_client=http_client,
        )
        _clients[cache_key] = client
    return client

@app.on_event("shutdown")
async def close_http_client():
    await http_client.aclose()


# ------------------------------------------------------------------ remote stop
# Failsafe you can use from another device (phone): stop every reply that is
# being generated right now, and optionally block new ones until you resume.
# Closing the upstream stream makes llama-server stop generating.
#   CONTROL_TOKEN : secret for the control page and buttons (env var on Render)
#   NTFY_TOPIC    : optional ntfy.sh topic; you get a notification after
#                   Stop / Restart / Resume (never while generating)
CONTROL_TOKEN = os.environ.get("CONTROL_TOKEN", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")

control_state = {"paused": False, "stopped": 0}
active_streams: set = set()  # one asyncio.Event per reply in progress


# JanitorAI, Render and Cloudflare can drop a connection that stays silent.
# After FIRST_WAIT seconds without a token the reply is opened anyway, and a
# comment line (ignored by the client) is sent every KEEPALIVE seconds. Sending
# also reveals that the client has left, so the model can be stopped.
FIRST_WAIT = 8.0
KEEPALIVE = 5.0


class StoppedByControl(Exception):
    pass


def check_token(token: str):
    if not CONTROL_TOKEN:
        raise HTTPException(status_code=503, detail="CONTROL_TOKEN is not set on the server")
    if not secrets.compare_digest(token or "", CONTROL_TOKEN):
        raise HTTPException(status_code=403, detail="Wrong token")


def stop_all_streams() -> int:
    n = 0
    for ev in list(active_streams):
        if not ev.is_set():
            ev.set()
            n += 1
    control_state["stopped"] += n
    return n


def control_page(token: str, note: str = "") -> HTMLResponse:
    t = html.escape(token, quote=True)
    paused = control_state["paused"]
    status = "PAUSED (new replies are blocked)" if paused else "running"
    color = "#c0392b" if paused else "#27ae60"
    body = f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>JProxy control</title><style>
body{{font-family:system-ui,sans-serif;max-width:420px;margin:2rem auto;padding:0 1rem}}
button{{width:100%;font-size:1.3rem;padding:1rem;margin:.4rem 0;border:0;border-radius:12px;color:#fff}}
.stop{{background:#c0392b}}.restart{{background:#2c3e50}}.resume{{background:#27ae60}}
</style></head><body>
<h2>JProxy control</h2>
<p>Status: <b style="color:{color}">{status}</b><br>Replies generating now: <b>{len(active_streams)}</b></p>
<p>{html.escape(note)}</p>
<form method="post" action="/control/stop?token={t}"><button class="stop">Stop (and block new replies)</button></form>
<form method="post" action="/control/restart?token={t}"><button class="restart">Restart (stop current reply, keep running)</button></form>
<form method="post" action="/control/resume?token={t}"><button class="resume">Resume</button></form>
</body></html>"""
    return HTMLResponse(body, headers={"Cache-Control": "no-store"})


@app.get("/control")
async def control_get(token: str = Query("")):
    check_token(token)
    return control_page(token)


@app.post("/control/stop")
async def control_stop(token: str = Query("")):
    check_token(token)
    control_state["paused"] = True
    n = stop_all_streams()
    print(f"CONTROL: stop ({n} replies stopped, paused)")
    await notify("AI stopped", f"Stopped {n} reply(s). New replies are blocked until you resume.", control_actions("resume", "open"))
    return control_page(token, f"Stopped {n} reply(s). New replies are blocked until you press Resume.")


@app.post("/control/restart")
async def control_restart(token: str = Query("")):
    check_token(token)
    control_state["paused"] = False
    n = stop_all_streams()
    print(f"CONTROL: restart ({n} replies stopped, running)")
    await notify("AI restarted", f"Stopped {n} reply(s). New replies work again.", control_actions("open"))
    return control_page(token, f"Stopped {n} reply(s). New replies work again.")


@app.post("/control/resume")
async def control_resume(token: str = Query("")):
    check_token(token)
    control_state["paused"] = False
    print("CONTROL: resume")
    await notify("AI resumed", "New replies work again.", control_actions("open"))
    return control_page(token, "Running again.")


async def notify(title: str, message: str, actions: str = ""):
    # Confirmation on your phone after Stop / Restart / Resume.
    if not NTFY_TOPIC:
        return
    headers = {"Title": title, "Tags": "robot"}
    if actions:
        headers["Actions"] = actions
    try:
        await http_client.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            content=message.encode(),
            headers=headers,
            timeout=10.0,
        )
    except Exception as e:
        print("NTFY failed:", e)


def control_actions(*names: str) -> str:
    if not (PUBLIC_URL and CONTROL_TOKEN):
        return ""
    base = f"{PUBLIC_URL}/control"
    parts = []
    for name in names:
        if name == "open":
            parts.append(f"view, Open control, {base}?token={CONTROL_TOKEN}")
        else:
            parts.append(
                f"http, {name.capitalize()}, {base}/{name}?token={CONTROL_TOKEN}, method=POST, clear=true"
            )
    return "; ".join(parts)

@app.get("/")
async def root():
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET"
    }
    with open("index.html", "r", encoding="utf-8") as html:
        return HTMLResponse(content=html.read(), headers=headers)

@app.get("/proxy")
async def redirect_to_root():
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET"
    }
    return RedirectResponse(url="/", headers=headers)

@app.options("/proxy")
async def preflight_handler():
    headers = {
        "Access-Control-Allow-Origin": "https://janitorai.com",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Max-Age": "600"
    }
    return Response(headers=headers)

@app.post("/proxy")
async def callApi(
    request: Request,
    url: str,
    reasoning: str = "true",
    reasoning_visibility: str = "",
    Authorization: str = Header(None)
):
    def normalize_base_url(raw_url: str) -> str:
        trimmed = raw_url.rstrip("/")
        suffix = "/chat/completions"
        if trimmed.endswith(suffix):
            trimmed = trimmed[: -len(suffix)]
        return trimmed.rstrip("/")

    url = normalize_base_url(url)

    def extra_body():
        if reasoning == "true":
            return {"chat_template_kwargs": {"thinking": True}}
        if reasoning == "false":
            return {"chat_template_kwargs": {"thinking": False}}
        return {}

    TRANSIENT_STATUS = {429, 500, 502, 503, 504, 529}
    TRANSIENT_MARKERS = (
        "resourceexhausted",
        "overloaded",
        "temporarily overloaded",
        "too many requests",
        "rate limit",
        "rate_limit"
    )

    def is_transient(e):
        msg = str(getattr(e, "body", None) or e).lower()
        status = getattr(e, "status_code", None)

        if status in TRANSIENT_STATUS:
            return True

        if any(marker in msg for marker in TRANSIENT_MARKERS):
            return True

        for code in TRANSIENT_STATUS:
            if f'"code":{code}' in msg or f"'code': {code}" in msg:
                return True

        return False

    def get_retry_after(e, default_delay):
        response = getattr(e, "response", None)

        if response is None:
            return default_delay

        try:
            value = response.headers.get("retry-after")
        except Exception:
            return default_delay

        if not value:
            return default_delay

        try:
            return max(0.0, float(value))
        except ValueError:
            pass

        try:
            retry_date = parsedate_to_datetime(value)

            if retry_date.tzinfo is None:
                retry_date = retry_date.replace(tzinfo=timezone.utc)

            delay = (
                retry_date - datetime.now(timezone.utc)
            ).total_seconds()

            return max(0.0, delay)
        except (TypeError, ValueError, OverflowError):
            return default_delay

    async def openai_stream_caller(
        data,
        url,
        key,
        max_retries=3,
        base_delay=1.5
    ):
        last_err = None

        # Async client on the shared pool: awaiting it yields the event
        # loop, so other requests keep being served while this one waits.
        client = get_client(url, key)

        for attempt in range(max_retries):
            completion = None

            try:
                request_data = dict(data)
                request_data["stream"] = True
                request_data["top_p"] = 0.95

                existing_extra_body = request_data.pop("extra_body", {}) or {}
                existing_extra_body.update(extra_body())

                completion = await client.chat.completions.create(
                    **request_data,
                    extra_body=existing_extra_body,
                    # One connection per reply: when the stream is closed
                    # (Stop/Restart, or the client leaves), the socket really
                    # closes, so llama-server sees it and cancels the
                    # generation instead of decoding on in the background.
                    extra_headers={"Connection": "close"},
                )

                first_chunk = await completion.__anext__()
                return first_chunk, completion

            except StopAsyncIteration:
                return None, completion

            except asyncio.CancelledError:
                # Stopped or client gone before the first token: close the
                # upstream connection so llama-server stops working on it.
                if completion is not None:
                    await completion.close()
                raise

            except OpenAIError as e:
                last_err = e

                status = getattr(e, "status_code", None)
                response = getattr(e, "response", None)

                print("NVIDIA STATUS:", status)
                print("NVIDIA BODY:", getattr(e, "body", None))

                if response is not None:
                    try:
                        print(
                            "NVIDIA HEADERS:",
                            dict(response.headers)
                        )
                    except Exception:
                        pass

                if is_transient(e) and attempt < max_retries - 1:
                    default_delay = base_delay * (2 ** attempt)
                    retry_after = get_retry_after(
                        e,
                        default_delay
                    )

                    delay = retry_after

                    if retry_after == default_delay:
                        delay += random.uniform(0.0, 0.5)

                    print(
                        f"Retrying in {delay:.2f}s "
                        f"(attempt {attempt + 1}/{max_retries - 1})"
                    )

                    await asyncio.sleep(delay)
                    continue

                raise HTTPException(
                    status_code=status or 502,
                    detail=str(getattr(e, "body", e))
                )

            except Exception as e:
                raise HTTPException(
                    status_code=502,
                    detail=str(e)
                )

        status = getattr(last_err, "status_code", None)

        raise HTTPException(
            status_code=status or 502,
            detail=str(
                getattr(
                    last_err,
                    "body",
                    last_err
                )
            )
        )

    async def completion_generator(first_chunk, completion):
        is_in_reasnoning = False

        async def chain():
            if first_chunk is not None:
                yield first_chunk
            it = completion.__aiter__()
            while True:
                if stop_event.is_set():
                    raise StoppedByControl()
                nxt = asyncio.ensure_future(it.__anext__())
                stop_wait = asyncio.ensure_future(stop_event.wait())
                try:
                    while True:
                        done, _ = await asyncio.wait(
                            {nxt, stop_wait},
                            timeout=KEEPALIVE,
                            return_when=asyncio.FIRST_COMPLETED
                        )
                        if done:
                            break
                        yield None  # still busy: send a keep-alive
                except BaseException:
                    nxt.cancel()
                    stop_wait.cancel()
                    raise
                if nxt in done:
                    stop_wait.cancel()
                    try:
                        c = nxt.result()
                    except StopAsyncIteration:
                        return
                    yield c
                else:
                    nxt.cancel()
                    raise StoppedByControl()

        try:
            async for chunk in chain():
                if chunk is None:
                    yield ": keep-alive\n\n"
                    continue

                if not chunk.choices:
                    continue

                if reasoning_visibility == "true":
                    if getattr(
                        chunk.choices[0].delta,
                        "reasoning_content",
                        None
                    ) is not None:

                        if not is_in_reasnoning:
                            is_in_reasnoning = True
                            yield (
                                'data: '
                                '{"choices":[{"delta":{"content":'
                                '" <think>"}}]}\n\n'
                            )

                        chunk.choices[0].delta.content = (
                            chunk.choices[0].delta.reasoning_content
                        )

                    else:
                        if is_in_reasnoning:
                            is_in_reasnoning = False
                            yield (
                                'data: '
                                '{"choices":[{"delta":{"content":'
                                '" </think>"}}]}\n\n'
                            )

                yield (
                    "data: "
                    + chunk.model_dump_json()
                    + "\n\n"
                )

        except StoppedByControl:
            yield (
                'data: {"choices":[{"delta":{"content":'
                '"\\n\\n⏹️ Stopped from your other device."}}]}\n\n'
            )

        except OpenAIError as e:
            err_msg = (
                str(e.body)
                if getattr(e, "body", None)
                else str(e)
            )

            err_msg = (
                err_msg
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", " ")
                .replace("\r", " ")
            )

            yield (
                'data: {"choices":[{"delta":{"content":"'
                + "⚠️ Proxy error: "
                + err_msg
                + '"}}]}\n\n'
            )

        except Exception as e:
            err_msg = (
                str(e)
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", " ")
                .replace("\r", " ")
            )

            yield (
                'data: {"choices":[{"delta":{"content":"'
                + "⚠️ Proxy error: "
                + err_msg
                + '"}}]}\n\n'
            )

        else:
            yield "data: [DONE]\n\n"
            return

        finally:
            active_streams.discard(stop_event)
            # Release the upstream connection, also when the client
            # disconnects mid-stream.
            try:
                await completion.close()
            except Exception:
                pass

        yield "data: [DONE]\n\n"

    async def pending_generator(call):
        # The model is still reading the prompt: keep the connection alive
        # until the first token, then continue with the normal stream.
        stop_wait = asyncio.ensure_future(stop_event.wait())
        handed_over = False
        message = None
        try:
            while not call.done() and not stop_event.is_set():
                yield ": keep-alive\n\n"
                await asyncio.wait(
                    {call, stop_wait},
                    timeout=KEEPALIVE,
                    return_when=asyncio.FIRST_COMPLETED
                )

            if not call.done():
                message = "\n\n⏹️ Stopped from your other device."
            else:
                try:
                    first_chunk, completion = call.result()
                except HTTPException as e:
                    message = f"⚠️ Proxy error: {e.detail}"
                except Exception as e:
                    message = f"⚠️ Proxy error: {e}"

            if message is not None:
                payload = {"choices": [{"delta": {"content": message}}]}
                yield "data: " + json.dumps(payload) + "\n\n"
                yield "data: [DONE]\n\n"
                return

            handed_over = True
            async for part in completion_generator(first_chunk, completion):
                yield part
        finally:
            stop_wait.cancel()
            if not handed_over:
                if not call.done():
                    print("Client left or stopped before the first token: cancelling the model")
                    call.cancel()
                active_streams.discard(stop_event)

    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid or empty JSON request body"
        )

    if not isinstance(data, dict):
        raise HTTPException(
            status_code=400,
            detail="JSON request body must be an object"
        )

    if Authorization is None:
        headers = {
            "Access-Control-Allow-Origin": "https://janitorai.com",
            "Access-Control-Allow-Credentials": "true"
        }

        raise HTTPException(
            status_code=401,
            detail="Missing Authorization header",
            headers=headers
        )

    key = Authorization.replace("Bearer ", "")

    headers = {
        "Access-Control-Allow-Origin": "https://janitorai.com",
        "Access-Control-Allow-Credentials": "true",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no"
    }

    if control_state["paused"]:
        raise HTTPException(
            status_code=503,
            detail="Paused from the control page. Press Resume there to continue.",
            headers=headers,
        )

    stop_event = asyncio.Event()
    active_streams.add(stop_event)
    try:
        # Waiting for the first token can take long (prompt processing),
        # so this wait can be stopped from the control page too.
        call = asyncio.ensure_future(openai_stream_caller(data, url, key))
        stop_wait = asyncio.ensure_future(stop_event.wait())
        await asyncio.wait(
            {call, stop_wait},
            timeout=FIRST_WAIT,
            return_when=asyncio.FIRST_COMPLETED
        )
        if not call.done() and not stop_event.is_set():
            stop_wait.cancel()
            return StreamingResponse(
                pending_generator(call),
                media_type="text/event-stream",
                headers=headers
            )
        if not call.done():
            call.cancel()
            raise HTTPException(status_code=499, detail="Stopped from your other device.")
        stop_wait.cancel()
        first_chunk, completion = call.result()
    except HTTPException as e:
        active_streams.discard(stop_event)
        if e.headers is None:
            e.headers = {}

        e.headers.update(headers)

        raise e
    except BaseException:
        active_streams.discard(stop_event)
        raise
    else:
        return StreamingResponse(
            completion_generator(
                first_chunk,
                completion
            ),
            media_type="text/event-stream",
            headers=headers
        )

@app.options("/proxy/blank")
async def blank_preflight_handler():
    return Response(
        headers={
            "Access-Control-Allow-Origin": "https://janitorai.com",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Max-Age": "600"
        }
    )

@app.post("/proxy/blank")
async def returnBlank(
    request: Request,
    text: str = "placeholder"
):
    def streaming_generator():
        safe_text = (
            str(text)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", " ")
            .replace("\n", " ")
        )

        yield (
            'data: {"choices":[{"delta":{"content":"'
            + safe_text
            + '"}}]}\n\n'
        )

        yield "data: [DONE]\n\n"

    return StreamingResponse(
        content=streaming_generator(),
        media_type="text/event-stream",
        headers={
            "Access-Control-Allow-Origin": "https://janitorai.com",
            "Access-Control-Allow-Credentials": "true",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )
