"""Локальные подписи, задаваемые владельцем. Метка не является разрешением на чтение."""
from __future__ import annotations

import json
import os
from collections import Counter

from desktop.core.control.document_text import PRIVATE_NAME, PRIVATE_TEXT


class Labels:
    def __init__(self, roots):
        self.items = {}
        # Ключ начинается с имени выбранного каталога. Не переносить описание с одного
        # одноимённого корня на другой, например с Desktop на OneDrive/Desktop.
        counts = Counter(root.name.lower() for root in roots)
        self.roots = {name for name, count in counts.items() if count == 1}
        raw = os.getenv("SAKURA_DOCUMENT_LABELS", "")
        if not raw or len(raw) > 16000:
            return
        try:
            values = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(values, dict) or len(values) > 128:
            return
        for key, label in values.items():
            if (not isinstance(label, str) or not 1 <= len(label) <= 320 or not label.isprintable()
                    or not key or len(key) > 480 or not key.isprintable() or ":" in key or "\\" in key
                    or any(p.startswith((".", "~")) or not p for p in key.removesuffix("/").split("/"))
                    or PRIVATE_NAME.search(label) or PRIVATE_TEXT.search(label)):
                continue
            self.items[key.lower()] = label

    def for_file(self, root, path):
        if not self.items or root.name.lower() not in self.roots:
            return ""
        # Строки пользователя только сравниваются с уже допущенными путями.
        parts = (root.name.lower(), *(s.lower() for s in path.relative_to(root).parts))
        keys = ["/".join(parts)]
        keys.extend("/".join(parts[:i]) + "/" for i in range(len(parts) - 1, 0, -1))
        return " ".join(self.items[key] for key in keys if key in self.items)
