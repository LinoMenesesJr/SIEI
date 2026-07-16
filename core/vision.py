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


import threading

# ---------------------------------------------------------------------------
# Rotación y gestión de múltiples APIs
# ---------------------------------------------------------------------------

class APIRotator:
    """
    Gestor hilo-seguro para rotar entre múltiples APIs cuando se agotan.
    Soporta tolerancia a fallos temporales (timeouts, pérdida de paquetes)
    antes de descartar una API por completo.
    """
    def __init__(self, api_configs, max_consecutive_failures=3):
        if isinstance(api_configs, dict):
            self.configs = [api_configs]
        elif isinstance(api_configs, list):
            self.configs = api_configs
        else:
            self.configs = []
        self.lock = threading.Lock()
        self.current_index = 0
        self.failed_indices = set()
        self.max_consecutive_failures = max_consecutive_failures
        # Contador de fallos consecutivos por cada objeto de configuración
        self.failures_count = {id(cfg): 0 for cfg in self.configs}

    def get_current_config(self):
        with self.lock:
            if not self.configs:
                return None
            for i in range(len(self.configs)):
                idx = (self.current_index + i) % len(self.configs)
                if idx not in self.failed_indices:
                    return self.configs[idx]
            # Si todas fallaron, reseteamos para darles una nueva oportunidad
            self.failed_indices.clear()
            for cfg in self.configs:
                self.failures_count[id(cfg)] = 0
            return self.configs[self.current_index]

    def mark_success(self, config):
        with self.lock:
            # Al tener éxito, restablecemos el contador de fallos a cero
            self.failures_count[id(config)] = 0

    def mark_failed(self, config, is_permanent=False):
        with self.lock:
            cfg_id = id(config)
            if is_permanent:
                # Error de cuota o credencial inválida (401, 403): descartar de inmediato
                self.failures_count[cfg_id] = self.max_consecutive_failures
            else:
                # Error temporal (429, timeout, conexión): incrementa contador
                self.failures_count[cfg_id] = self.failures_count.get(cfg_id, 0) + 1

            if self.failures_count[cfg_id] >= self.max_consecutive_failures:
                for idx, cfg in enumerate(self.configs):
                    if cfg is config:
                        self.failed_indices.add(idx)
                        # Rotar si la fallida era la activa actualmente
                        if idx == self.current_index:
                            self.current_index = (self.current_index + 1) % len(self.configs)
                        break


# ---------------------------------------------------------------------------
# Llamada al modelo
# ---------------------------------------------------------------------------

def call_vision_model(ref_b64, post_b64, prompt, cfg, main_cfg=None):
    """
    Envía las dos imágenes (antes/después) al modelo de visión junto con el prompt.
    Soporta paso de un APIRotator para alternar automáticamente en caso de fallas.

    Parámetros:
        ref_b64   : imagen de referencia PRE-EVENTO en base64
        post_b64  : imagen drone POST-EVENTO en base64
        prompt    : string con las instrucciones para el modelo
        cfg       : dict de configuración API o una instancia de APIRotator
        main_cfg  : dict de configuración principal (contiene configs de Telegram)

    Retorna:
        (eval_res, usage, error)
        - eval_res : dict con 'infraestructuras' si tuvo éxito, None si falló
        - usage    : dict con 'prompt_tokens' y 'completion_tokens'
        - error    : string con el mensaje de error, o None si tuvo éxito
    """
    max_retries = 4
    if hasattr(cfg, "get_current_config"):
        rotator_configs = getattr(cfg, "configs", [])
        if isinstance(rotator_configs, list):
            max_retries = max(max_retries, len(rotator_configs) * 2)
    elif isinstance(cfg, dict):
        max_retries = cfg.get("max_retries", 4)

    eval_res   = None
    usage      = {"prompt_tokens": 0, "completion_tokens": 0}
    last_error = None

    for attempt in range(max_retries):
        active_cfg = cfg.get_current_config() if hasattr(cfg, "get_current_config") else cfg
        if not active_cfg:
            last_error = "No hay configuraciones de API disponibles."
            break

        payload = {
            "model": active_cfg["model"],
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
            "temperature": active_cfg.get("temperature", 0.1),
        }

        headers = {
            "Authorization": f"Bearer {active_cfg['key']}",
            "Content-Type": "application/json",
        }

        timeout = active_cfg.get("timeout_seconds", 90)

        try:
            response = requests.post(
                active_cfg["url"],
                headers=headers,
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
            res_json = response.json()
            content  = res_json["choices"][0]["message"]["content"]
            usage    = res_json.get("usage", usage)
            eval_res = clean_json_response(content)

            # Notificar éxito para reiniciar contadores de fallo
            if hasattr(cfg, "mark_success"):
                cfg.mark_success(active_cfg)
            break

        except Exception as e:
            last_error = str(e)
            
            # Detectar si el error es de límite de tarifa o credenciales/cuota
            status_code = None
            if hasattr(e, "response") and e.response is not None:
                status_code = getattr(e.response, "status_code", None)
            
            is_rate_limit = (status_code == 429) or ("429" in last_error)
            is_permanent = (status_code in [401, 403]) or ("401" in last_error) or ("403" in last_error)

            # Notificar error a Telegram (excluyendo advertencias de Rate Limit que el rotador maneja en silencio)
            if main_cfg and main_cfg.get("telegram", {}).get("enabled", False) and not is_rate_limit:
                try:
                    tg_token = main_cfg["telegram"]["token"]
                    tg_chat_id = main_cfg["telegram"]["chat_id"]
                    err_type = "Rate Limit (429)" if is_rate_limit else "API Error"
                    alert_text = (
                        f"⚠️ <b>SIEI Alerta API:</b>\n"
                        f"• URL: <code>{active_cfg['url']}</code>\n"
                        f"• Modelo: {active_cfg['model']}\n"
                        f"• Tipo de Error: {err_type}\n"
                        f"• Detalle: <code>{last_error[:200]}</code>\n"
                        f"• Intento: {attempt + 1}/{max_retries}"
                    )
                    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    requests.post(url, json={"chat_id": tg_chat_id, "text": alert_text, "parse_mode": "HTML"}, timeout=5)
                except Exception:
                    pass

            if hasattr(cfg, "mark_failed"):
                # Notificar fallo. Si no es un error permanente, se acumula el fallo
                # para tolerar caídas temporales de conexión o pérdida de paquetes.
                old_active = active_cfg
                cfg.mark_failed(active_cfg, is_permanent=is_permanent)
                new_active = cfg.get_current_config()
                if old_active is not new_active and main_cfg and main_cfg.get("telegram", {}).get("enabled", False) and is_permanent:
                    try:
                        tg_token = main_cfg["telegram"]["token"]
                        tg_chat_id = main_cfg["telegram"]["chat_id"]
                        rot_text = (
                            f"🔄 <b>SIEI - Rotación de API:</b>\n"
                            f"La API anterior falló. Cambiando a:\n"
                            f"• URL: <code>{new_active['url']}</code>\n"
                            f"• Modelo: {new_active['model']}"
                        )
                        url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                        requests.post(url, json={"chat_id": tg_chat_id, "text": rot_text, "parse_mode": "HTML"}, timeout=5)
                    except Exception:
                        pass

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
