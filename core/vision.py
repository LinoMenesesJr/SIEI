"""
core/vision.py
SIEI – Llamadas al modelo de visión vía API.

Responsabilidades:
  - Construir el payload con las dos imágenes base64 + el prompt
  - Enviar la solicitud al modelo con reintentos y manejo de rate limit
  - Limpiar y parsear la respuesta JSON del modelo
  - Calcular el costo estimado de la llamada
"""

import re
import json
import time
import requests


# ---------------------------------------------------------------------------
# Limpieza de respuesta JSON
# ---------------------------------------------------------------------------

def clean_json_response(text):
    """
    Extrae el JSON limpio de la respuesta del modelo,
    eliminando tags <think>...</think> y bloques ```json ... ```.
    """
    # Eliminar bloque de razonamiento de modelos como DeepSeek / minimax-m3
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = text.replace("```json", "").replace("```", "").strip()
    return json.loads(text)


# ---------------------------------------------------------------------------
# Llamada al modelo
# ---------------------------------------------------------------------------

def call_vision_model(ref_b64, post_b64, prompt, cfg):
    """
    Envía las dos imágenes (antes/después) al modelo de visión junto con el prompt.

    Parámetros:
        ref_b64   : imagen de referencia PRE-EVENTO en base64
        post_b64  : imagen drone POST-EVENTO en base64
        prompt    : string con las instrucciones para el modelo
        cfg       : sección 'api' del config (dict con key, url, model, temperature, etc.)

    Retorna:
        (eval_res, usage, error)
        - eval_res : dict con 'infraestructuras' si tuvo éxito, None si falló
        - usage    : dict con 'prompt_tokens' y 'completion_tokens'
        - error    : string con el mensaje de error, o None si tuvo éxito
    """
    payload = {
        "model": cfg["model"],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{ref_b64}"}},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{post_b64}"}},
                ],
            }
        ],
        "temperature": cfg.get("temperature", 0.1),
    }

    headers = {
        "Authorization": f"Bearer {cfg['key']}",
        "Content-Type": "application/json",
    }

    max_retries = cfg.get("max_retries", 4)
    timeout     = cfg.get("timeout_seconds", 90)

    eval_res   = None
    usage      = {"prompt_tokens": 0, "completion_tokens": 0}
    last_error = None

    for attempt in range(max_retries):
        try:
            response = requests.post(
                cfg["url"],
                headers=headers,
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
            res_json = response.json()
            content  = res_json["choices"][0]["message"]["content"]
            usage    = res_json.get("usage", usage)
            eval_res = clean_json_response(content)
            break

        except Exception as e:
            last_error = str(e)
            is_rate_limit = "429" in last_error or (
                "response" in dir(e) and hasattr(e, "response") and
                e.response is not None and e.response.status_code == 429
            )
            wait = (30 if is_rate_limit else 5) * (attempt + 1)
            if attempt < max_retries - 1:
                time.sleep(wait)

    if eval_res is None:
        return None, usage, f"API Error tras {max_retries} intentos: {last_error}"

    return eval_res, usage, None


# ---------------------------------------------------------------------------
# Cálculo de costo estimado
# ---------------------------------------------------------------------------

def estimate_cost(usage):
    """
    Calcula el costo estimado de una llamada a la API.
    Precios del modelo minimax-m3 en OpenCode:
      - Input:  $0.30 / 1M tokens
      - Output: $1.20 / 1M tokens
    Ajusta estos valores si usas otro modelo o proveedor.
    """
    p_tokens = usage.get("prompt_tokens", 0)
    c_tokens = usage.get("completion_tokens", 0)
    return (p_tokens * 0.30 / 1_000_000) + (c_tokens * 1.20 / 1_000_000)
