"""Talks to the hub. A proposal is never lost: if the hub does not answer it waits
in a local file and is sent again. Sending twice is safe, the hub recognises it."""
import json
import logging
import os
import threading
import time

import requests

logger = logging.getLogger(__name__)


class HubUnavailable(Exception):
    pass


class HubClient:
    def __init__(self, url: str, key: str, spool_path: str, timeout: float = 5):
        self.url, self.key = url.rstrip("/"), key
        self.spool_path, self.timeout = spool_path, timeout
        self._lock = threading.Lock()

    def call(self, method: str, path: str, timeout: float = None, **kwargs):
        try:
            r = requests.request(method, self.url + path, timeout=timeout or self.timeout,
                                 headers={"X-Hub-Key": self.key}, **kwargs)
        except requests.RequestException as e:
            raise HubUnavailable("L'hub non risponde.") from e
        if r.status_code >= 500 or r.status_code in (401, 403):
            raise HubUnavailable(f"L'hub ha risposto {r.status_code}.")
        data = r.json()
        if r.status_code >= 400:
            raise ValueError(data.get("detail") or f"Richiesta rifiutata dall'hub ({r.status_code}).")
        return data

    def propose(self, proposal: dict) -> dict:
        try:
            return {"proposta": self.call("POST", "/proposte", json=proposal)["id"]}
        except HubUnavailable as e:
            logger.warning(f"Proposal kept locally: {e}")
            with self._lock:
                os.makedirs(os.path.dirname(self.spool_path), exist_ok=True)
                with open(self.spool_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(proposal, ensure_ascii=False) + "\n")
            return {"proposta": None, "nota_tecnica": "L'hub non risponde: la proposta è conservata "
                                                      "e verrà consegnata appena torna."}

    def flush(self) -> int:
        """Deliver what was kept while the hub was away. Returns how many went through."""
        with self._lock:
            if not os.path.exists(self.spool_path):
                return 0
            with open(self.spool_path, encoding="utf-8") as f:
                waiting = [json.loads(line) for line in f if line.strip()]
            left, sent = [], 0
            for i, proposal in enumerate(waiting):
                try:
                    self.call("POST", "/proposte", json=proposal)
                    sent += 1
                except HubUnavailable:
                    left = waiting[i:]
                    break
                except ValueError as e:
                    logger.error(f"Proposal refused by the hub, kept aside: {e}")
                    with open(self.spool_path + ".rifiutate", "a", encoding="utf-8") as f:
                        f.write(json.dumps(proposal, ensure_ascii=False) + "\n")
            tmp = self.spool_path + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(json.dumps(p, ensure_ascii=False) + "\n" for p in left)
            os.replace(tmp, self.spool_path)
            return sent

    def start_retry(self, every: float = 60) -> None:
        def loop():
            while True:
                time.sleep(every)
                try:
                    self.flush()
                except Exception as e:
                    logger.error(f"Hub retry error: {e}")
        threading.Thread(target=loop, daemon=True, name="hub-retry").start()
