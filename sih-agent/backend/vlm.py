import base64
import io
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests
from PIL import Image


VLM_MODE = os.getenv("VLM_MODE", "fast").lower().strip()
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
MODEL = "qwen2.5vl:3b"
OLLAMA_TIMEOUT = 120
MAX_IMAGE_SIZE = 448
JPEG_QUALITY = 55


SYSTEM_PROMPT = """
You are a privacy-aware browser computer-use agent.

You receive:
1. A SANITIZED screenshot.
2. Safe DOM metadata.
3. A user browser task.

The screenshot has already been redacted locally.

Never request, reconstruct, infer, expose, or repeat sensitive
values from the webpage.

Allowed actions:
- click
- type
- scroll
- wait
- none

Return ONLY JSON:

{
  "action": "click",
  "x": 100,
  "y": 100,
  "text": "",
  "amount": 0,
  "confidence": 0.0,
  "reason": "short explanation"
}

For type:
- text MUST come only from the explicit user task.
- Never copy a sensitive value from the page.
- Never type into password/credential fields.

For scrolling:
- If the requested target exists in safe DOM metadata but is
  outside the current viewport, return "scroll".
- Do not attempt to click an off-screen coordinate.
- After scrolling, the browser will provide a fresh sanitized
  screenshot and safe DOM state.

If uncertain, return action "none".
"""


def optimize_image(encoded_image: str) -> str:
    try:
        image_bytes = base64.b64decode(encoded_image)
        image = Image.open(io.BytesIO(image_bytes))

        print(f"[VLM] Original image: {image.width}x{image.height}")

        image.thumbnail(
            (MAX_IMAGE_SIZE, MAX_IMAGE_SIZE),
            Image.Resampling.LANCZOS
        )

        print(f"[VLM] Optimized image: {image.width}x{image.height}")

        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")

        output = io.BytesIO()

        image.save(
            output,
            format="JPEG",
            quality=JPEG_QUALITY,
            optimize=True
        )

        optimized = output.getvalue()

        print(
            f"[VLM] Optimized image size: "
            f"{len(optimized) / 1024:.1f} KB"
        )

        return base64.b64encode(
            optimized
        ).decode("utf-8")

    except Exception as exc:
        print(f"[VLM] Image optimization failed: {exc}")
        return encoded_image


def normalize_text(value: Any) -> str:
    return re.sub(
        r"\s+",
        " ",
        str(value or "")
    ).strip()


def task_lower(task: str) -> str:
    return normalize_text(task).lower()


TYPE_VERBS = (
    "type",
    "enter",
    "fill",
    "write",
    "input",
    "insert",
    "put",
    "change",
    "set",
    "update",
    "edit",
    "replace",
    "modify",
)


def extract_explicit_type_value(
    task: str
) -> Optional[str]:

    """
    Extract ONLY text explicitly quoted by the user.
    """

    source = task or ""

    # Prefer a quoted value explicitly preceded by to/with/into/as
    # (e.g., change phone from "111" to "1234567890").
    targeted_match = re.search(
        r"""\b(?:to|with|into|as)\s+(?:["“](.*?)["”]|['‘](.*?)['’])""",
        source,
        flags=re.DOTALL | re.IGNORECASE
    )

    if targeted_match:
        value = normalize_text(
            targeted_match.group(1)
            if targeted_match.group(1) is not None
            else targeted_match.group(2)
        )
        if value:
            return value

    patterns = [
        r"""["“](.*?)["”]""",
        r"""['‘](.*?)['’]"""
    ]

    for pattern in patterns:

        match = re.search(
            pattern,
            source,
            flags=re.DOTALL
        )

        if match:
            value = normalize_text(match.group(1))

            if value:
                return value

    return None


def is_type_task(
    task: str
) -> bool:

    t = task_lower(task)

    has_type_verb = any(
        re.search(rf"\b{re.escape(verb)}\b", t)
        for verb in TYPE_VERBS
    )

    has_explicit_value = (
        extract_explicit_type_value(task) is not None
    )

    return (
        has_type_verb and
        has_explicit_value
    )


def has_explicit_scroll_down(
    task: str
) -> bool:

    t = task_lower(task)

    return (
        "scroll down" in t or
        "scroll downward" in t
    )


def has_explicit_scroll_up(
    task: str
) -> bool:

    t = task_lower(task)

    return (
        "scroll up" in t or
        "scroll upward" in t
    )


def dom_text(
    element: Dict[str, Any]
) -> str:

    return normalize_text(
        " ".join(
            [
                str(element.get("label") or ""),
                str(element.get("text") or ""),
                str(element.get("aria") or ""),
                str(element.get("aria-label") or ""),
                str(element.get("placeholder") or ""),
                str(element.get("name") or ""),
                str(element.get("id") or "")
            ]
        )
    )


def target_name(
    element: Dict[str, Any]
) -> str:

    return dom_text(element).lower()


def element_in_viewport(
    element: Dict[str, Any]
) -> bool:

    value = element.get("in_viewport")

    if isinstance(value, bool):
        return value

    try:
        x = float(element.get("x", 0) or 0)
        y = float(element.get("y", 0) or 0)
        width = float(element.get("width", 0) or 0)
        height = float(element.get("height", 0) or 0)

        return (
            x + width > 0 and
            y + height > 0
        )

    except Exception:
        return True


def is_button_element(
    element: Dict[str, Any]
) -> bool:

    tag = str(
        element.get("tag") or ""
    ).lower()

    element_type = str(
        element.get("type") or ""
    ).lower()

    role = str(
        element.get("role") or ""
    ).lower()

    if tag in ("button", "a"):
        return True

    if element_type in (
        "submit",
        "button",
        "reset"
    ):
        return True

    if role in (
        "button",
        "link"
    ):
        return True

    return bool(
        element.get(
            "is_button",
            False
        )
    )


def element_is_sensitive(
    element: Dict[str, Any],
    detections: List[Dict[str, Any]]
) -> bool:

    element_type = str(
        element.get("type") or ""
    ).lower()

    element_name = target_name(element)

    if element_type == "password":
        return True

    if (
        "password" in element_name or
        "credential" in element_name or
        "otp" in element_name
    ):
        return True

    if is_button_element(element):
        return False

    try:
        x = float(element.get("x", 0) or 0)
        y = float(element.get("y", 0) or 0)
        w = float(element.get("width", 0) or 0)
        h = float(element.get("height", 0) or 0)

        right = x + w
        bottom = y + h

        for detection in detections:

            rect = detection.get("rect") or {}

            dl = float(
                rect.get(
                    "left",
                    detection.get("x", 0)
                ) or 0
            )

            dt = float(
                rect.get(
                    "top",
                    detection.get("y", 0)
                ) or 0
            )

            dr = float(
                rect.get(
                    "right",
                    dl + float(
                        rect.get(
                            "width",
                            detection.get("width", 0)
                        ) or 0
                    )
                )
            )

            db = float(
                rect.get(
                    "bottom",
                    dt + float(
                        rect.get(
                            "height",
                            detection.get("height", 0)
                        ) or 0
                    )
                )
            )

            overlap = (
                x < dr and
                right > dl and
                y < db and
                bottom > dt
            )

            if overlap:
                return True

    except Exception:
        pass

    return False


def element_center(
    element: Dict[str, Any]
) -> tuple[int, int]:

    x = float(element.get("x", 0) or 0)
    y = float(element.get("y", 0) or 0)
    w = float(element.get("width", 0) or 0)
    h = float(element.get("height", 0) or 0)

    return (
        int(round(x + w / 2)),
        int(round(y + h / 2))
    )


def element_document_y(
    element: Dict[str, Any]
) -> float:

    try:
        if element.get("document_y") is not None:
            return float(
                element.get("document_y")
            )
    except Exception:
        pass

    try:
        return float(
            element.get("y", 0) or 0
        )
    except Exception:
        return 0.0


FIELD_ALIASES = {
    "full name": [
        "full name",
        "name",
        "applicant name",
        "citizen name"
    ],
    "email": [
        "email",
        "email address",
        "e-mail"
    ],
    "phone": [
        "phone",
        "mobile",
        "mobile number",
        "phone number",
        "contact number"
    ],
    "submit": [
        "submit",
        "submit application",
        "submit form"
    ]
}


def canonicalize_field_target(
    candidate: str
) -> str:

    candidate_lower = normalize_text(candidate).lower()

    if not candidate_lower:
        return ""

    for canonical, aliases in FIELD_ALIASES.items():

        for alias in aliases:

            alias_lower = alias.lower()

            if (
                candidate_lower == alias_lower
                or
                alias_lower in candidate_lower
            ):
                return canonical

    return candidate_lower


def extract_requested_target(
    task: str
) -> str:

    t = task_lower(task)

    # --------------------------------------------------------
    # FIELD TARGETS
    # --------------------------------------------------------

    field_patterns = [
        r"\bfill\s+(?:the\s+)?([a-z][a-z0-9 _-]*?)\s+field\b",
        r"\b(?:enter|write|input|insert|put)\s+(?:.*?\s+)?in(?:to)?\s+(?:the\s+)?([a-z][a-z0-9 _-]*?)\s+field\b",
        r"\bin\s+(?:the\s+)?([a-z][a-z0-9 _-]*?)\s+field\b",
        r"\binto\s+(?:the\s+)?([a-z][a-z0-9 _-]*?)\s+field\b",
        r"\bto\s+(?:the\s+)?([a-z][a-z0-9 _-]*?)\s+field\b",
        r"\b([a-z][a-z0-9 _-]*)\s+field\b",
    ]

    for pattern in field_patterns:

        match = re.search(
            pattern,
            t
        )

        if match:

            candidate = normalize_text(
                match.group(1)
            )

            if candidate:
                return canonicalize_field_target(candidate)

    # --------------------------------------------------------
    # GENERIC TYPE / CHANGE TARGETS WITHOUT LITERAL "field"
    # e.g. change PHONE number to "1234567890"
    #      type "hello" into search
    #      set email to "a@b.com"
    # --------------------------------------------------------

    if is_type_task(task):

        # Isolate first typing clause if an unsplit compound task arrives
        stripped = re.sub(
            r"""["“].*?["”]|['‘].*?['’]""",
            " ",
            task or "",
            flags=re.DOTALL
        )
        stripped = re.split(
            r"\b(?:and\s+then|then|and)\s+(?:click|press|select|submit|scroll|wait)\b|;",
            stripped,
            maxsplit=1,
            flags=re.IGNORECASE
        )[0]
        stripped = normalize_text(stripped).lower()

        verb_alt = "|".join(re.escape(v) for v in TYPE_VERBS)
        stripped = re.sub(
            rf"^(?:{verb_alt})\b\s*",
            "",
            stripped
        )
        stripped = re.sub(
            r"\b(?:in|into|to|with|as|from|for|of|on)\b",
            " ",
            stripped
        )
        stripped = re.sub(
            r"\b(?:the|a|an|field|input|textbox|text box|element|box|value)\b",
            " ",
            stripped
        )
        stripped = normalize_text(stripped)

        if stripped:
            return canonicalize_field_target(stripped)

    # --------------------------------------------------------
    # GENERIC BUTTON TARGETS
    # --------------------------------------------------------

    button_patterns = [
        r"\bclick\s+(?:the\s+)?(.+?)\s+button\b",
        r"\bpress\s+(?:the\s+)?(.+?)\s+button\b",
        r"\bselect\s+(?:the\s+)?(.+?)\s+button\b",
        r"\bclick\s+(?:the\s+)?(.+?)\s*$",
        r"\bpress\s+(?:the\s+)?(.+?)\s*$",
        r"\bselect\s+(?:the\s+)?(.+?)\s*$",
    ]

    for pattern in button_patterns:

        match = re.search(
            pattern,
            t
        )

        if match:

            candidate = normalize_text(
                re.sub(
                    r"\s+(?:button|link|element)\s*$",
                    "",
                    re.sub(r"[.!?,;:]+$", "", match.group(1)).strip()
                )
            )
            candidate = re.sub(r"[.!?,;:]+$", "", candidate).strip()

            if candidate in (
                "submit",
                "submit form",
                "submit application",
            ):
                return "submit"

            if candidate:
                return candidate

    # --------------------------------------------------------
    # SUBMIT
    # --------------------------------------------------------

    submit_patterns = [
        r"\bclick\s+(?:the\s+)?submit\b",
        r"\bpress\s+(?:the\s+)?submit\b",
        r"\bselect\s+(?:the\s+)?submit\b",
        r"\bsubmit\s+(?:the\s+)?form\b",
        r"\bsubmit\s+(?:the\s+)?application\b",
    ]

    for pattern in submit_patterns:

        if re.search(
            pattern,
            t
        ):
            return "submit"

    # --------------------------------------------------------
    # FIELD ALIASES
    # --------------------------------------------------------

    for canonical, aliases in FIELD_ALIASES.items():

        for alias in aliases:

            if alias.lower() in t:
                return canonical

    return ""

def score_element_for_target(
    element: Dict[str, Any],
    target: str
) -> float:

    target_text = (
        str(target or "")
        .lower()
        .strip()
    )

    if not target_text:
        return 0.0

    tag = (
        str(element.get("tag") or "")
        .lower()
        .strip()
    )

    element_type = (
        str(element.get("type") or "")
        .lower()
        .strip()
    )

    role = (
        str(element.get("role") or "")
        .lower()
        .strip()
    )

    name = (
        str(element.get("name") or "")
        .lower()
        .strip()
    )

    element_id = (
        str(element.get("id") or "")
        .lower()
        .strip()
    )

    placeholder = (
        str(element.get("placeholder") or "")
        .lower()
        .strip()
    )

    aria_label = (
        str(
            element.get("aria-label")
            or element.get("aria")
            or ""
        )
        .lower()
        .strip()
    )

    title = (
        str(element.get("title") or "")
        .lower()
        .strip()
    )

    value = (
        str(element.get("value") or "")
        .lower()
        .strip()
    )

    text = (
        str(
            element.get("text")
            or element.get("text_content")
            or element.get("inner_text")
            or ""
        )
        .lower()
        .strip()
    )

    if target_text in (
        "submit",
        "submit button",
        "submit form",
        "submission"
    ):

        score = 0.0

        if (
            tag == "input" and
            element_type == "submit"
        ):
            score += 100

        if tag == "button":
            score += 40

        if role == "button":
            score += 35

        searchable_fields = [
            text,
            value,
            name,
            element_id,
            aria_label,
            title
        ]

        for field in searchable_fields:

            if "submit" in field:
                score += 30

        if (
            "submit" in name or
            "submit" in element_id or
            "submit" in aria_label or
            "submit" in title
        ):
            score += 20

        return score

    score = 0.0

    target_words = [
        word
        for word in target_text.split()
        if word
    ]

    def compact(value):
        return re.sub(
            r"[^a-z0-9]+",
            "",
            str(value or "").lower()
        )

    target_compact = compact(target_text)

    searchable_fields = [
        (
            "text",
            text,
            50
        ),
        (
            "label",
            str(
                element.get("label") or ""
            ).lower().strip(),
            50
        ),
        (
            "aria-label",
            aria_label,
            45
        ),
        (
            "placeholder",
            placeholder,
            40
        ),
        (
            "name",
            name,
            35
        ),
        (
            "id",
            element_id,
            30
        ),
        (
            "title",
            title,
            30
        ),
        (
            "value",
            value,
            25
        )
    ]

    for (
        field_name,
        field_value,
        field_score
    ) in searchable_fields:

        if not field_value:
            continue

        field_compact = compact(
            field_value
        )

        if field_compact == target_compact:
            score += field_score + 15

        elif target_text in field_value:
            score += field_score * 0.8

        elif (
            target_compact and
            target_compact in field_compact
        ):
            score += field_score * 0.8

        else:

            matched_words = sum(
                1
                for word in target_words
                if word in field_value
            )

            if matched_words:
                score += (
                    field_score *
                    (
                        matched_words /
                        len(target_words)
                    ) *
                    0.6
                )

    if (
        score > 0 and
        tag in (
            "input",
            "textarea"
        )
    ):
        score += 5

    return score


def find_best_element(
    dom_elements: List[Dict[str, Any]],
    target: str,
    detections: List[Dict[str, Any]],
    require_input: bool = False,
    require_button: bool = False
) -> Optional[Dict[str, Any]]:

    print()
    print("========== DOM ELEMENTS RECEIVED ==========")

    for i, element in enumerate(dom_elements):

        print(
            f"[DOM {i}]",
            {
                "tag": element.get("tag"),
                "type": element.get("type"),
                "role": element.get("role"),
                "text": element.get("text"),
                "label": element.get("label"),
                "name": element.get("name"),
                "id": element.get("id"),
                "aria-label": element.get("aria-label"),
                "placeholder": element.get("placeholder"),
                "in_viewport": element.get("in_viewport"),
                "document_y": element.get("document_y")
            }
        )

    print("==========================================")

    candidates = []

    print(
        f"[FIND ELEMENT] "
        f"target='{target}' "
        f"require_input={require_input} "
        f"require_button={require_button}"
    )

    for element in dom_elements:

        tag = str(
            element.get("tag") or ""
        ).lower()

        element_type = str(
            element.get("type") or ""
        ).lower()

        if require_input:

            if tag not in (
                "input",
                "textarea"
            ):
                continue

        if require_button:

            if not is_button_element(element):
                continue

        is_sensitive = element_is_sensitive(
            element,
            detections
        )

        if is_sensitive:

            element_name = target_name(
                element
            ).lower()

            if (
                element_type == "password"
                or "password" in element_name
                or "credential" in element_name
                or "otp" in element_name
            ):

                print(
                    "[PRIVACY] BLOCKED sensitive control:",
                    {
                        "tag": tag,
                        "type": element_type,
                        "label": element.get("label"),
                        "text": element.get("text")
                    }
                )

                continue

            if require_input:

                print(
                    "[PRIVACY] Allowing explicit "
                    "editable-field target resolution:",
                    {
                        "tag": tag,
                        "type": element_type,
                        "label": element.get("label"),
                        "text": element.get("text")
                    }
                )

            else:
                continue

        score = score_element_for_target(
            element,
            target
        )

        if score > 0:

            candidates.append(
                (
                    score,
                    element
                )
            )

    if not candidates:

        print(
            "[FIND ELEMENT] "
            f"No candidate found for target='{target}' "
            f"require_input={require_input} "
            f"require_button={require_button}"
        )

        return None

    candidates.sort(
        key=lambda item: item[0],
        reverse=True
    )

    best_score, best_element = candidates[0]

    print(
        "[FIND ELEMENT] Best match:",
        {
            "target": target,
            "score": best_score,
            "tag": best_element.get("tag"),
            "type": best_element.get("type"),
            "role": best_element.get("role"),
            "label": best_element.get("label"),
            "text": best_element.get("text"),
            "x": best_element.get("x"),
            "y": best_element.get("y"),
            "in_viewport": best_element.get("in_viewport"),
            "document_y": best_element.get("document_y")
        }
    )

    return best_element


def find_target_state(
    dom_elements: List[Dict[str, Any]],
    target: str,
    detections: List[Dict[str, Any]],
    require_input: bool = False,
    require_button: bool = False
) -> tuple[
    Optional[Dict[str, Any]],
    Optional[Dict[str, Any]]
]:

    # Phase 6:
    # Known editable targets must resolve against input fields.
    # ("submit" is a button/submit control, never an editable text field.)
    if target in FIELD_ALIASES and target != "submit":
        require_input = True

    candidates = []

    for element in dom_elements:

        tag = str(
            element.get("tag") or ""
        ).lower()

        element_type = str(
            element.get("type") or ""
        ).lower()

        if require_input:

            if tag not in (
                "input",
                "textarea"
            ):
                continue

        if require_button:

            if not is_button_element(element):
                continue

        is_sensitive = element_is_sensitive(
            element,
            detections
        )

        if is_sensitive:

            element_name = target_name(
                element
            ).lower()

            hard_blocked = (
                element_type == "password"
                or "password" in element_name
                or "credential" in element_name
                or "otp" in element_name
            )

            if hard_blocked:
                continue

            if not require_input:
                continue

        score = score_element_for_target(
            element,
            target
        )

        if score > 0:

            candidates.append(
                (
                    score,
                    element
                )
            )

    if not candidates:
        return (
            None,
            None
        )

    candidates.sort(
        key=lambda item: (
            item[0],
            1 if element_in_viewport(
                item[1]
            ) else 0
        ),
        reverse=True
    )

    best_score, best_element = candidates[0]

    return (
        best_element,
        {
            "score": best_score,
            "in_viewport": element_in_viewport(
                best_element
            )
        }
    )


def calculate_scroll_amount(
    element: Dict[str, Any],
    task: str
) -> int:

    try:

        y = float(
            element.get("y", 0) or 0
        )

        height = float(
            element.get("height", 0) or 0
        )

        document_y = element_document_y(
            element
        )

        viewport_height = float(
            element.get(
                "_viewport_height",
                0
            ) or 0
        )

        if viewport_height <= 0:
            viewport_height = 700

        if y > viewport_height:

            amount = (
                y -
                viewport_height * 0.65
            )

            if amount < 250:
                amount = 400

            return int(
                max(
                    250,
                    min(
                        1000,
                        amount
                    )
                )
            )

        if y + height < 0:

            amount = (
                y -
                viewport_height * 0.35
            )

            if amount > -250:
                amount = -400

            return int(
                min(
                    -250,
                    max(
                        -1000,
                        amount
                    )
                )
            )

        if document_y > 0:
            return 600

    except Exception:
        pass

    return 600


def plan_scroll_to_target(
    element: Dict[str, Any],
    task: str,
    start: float
) -> Dict[str, Any]:

    amount = calculate_scroll_amount(
        element,
        task
    )

    latency = (
        time.perf_counter() -
        start
    ) * 1000

    target_label = normalize_text(
        element.get("label")
        or element.get("text")
        or "requested target"
    )

    direction = (
        "down"
        if amount > 0
        else "up"
    )

    print(
        f"[FAST PLANNER] "
        f"target '{target_label}' is off-screen"
    )

    print(
        f"[FAST PLANNER] "
        f"scrolling {direction}: {amount}px"
    )

    print(
        f"[FAST PLANNER] "
        f"latency={latency:.2f} ms"
    )

    return {
        "action": "scroll",
        "x": 0,
        "y": 0,
        "text": "",
        "amount": amount,
        "confidence": 0.97,
        "reason": (
            f"Target '{target_label}' exists in safe DOM "
            f"metadata but is outside the current viewport. "
            f"Scrolling {direction} before re-perception."
        ),
        "vlm_latency_ms": round(
            latency,
            2
        )
    }


def fast_plan(
    task: str,
    dom_elements: List[Dict[str, Any]],
    detections: List[Dict[str, Any]]
) -> Dict[str, Any]:

    start = time.perf_counter()

    print()
    print("==========================================")
    print("[ACTION PLANNER]")
    print("==========================================")
    print("Mode                 : fast")
    print(
        f"Safe DOM elements    : "
        f"{len(dom_elements)}"
    )
    print(
        f"Local PII detections : "
        f"{len(detections)}"
    )
    print(
        f"Task                 : "
        f"{task}"
    )

    t = task_lower(task)
    print()
    print("[PHASE 6][DEBUG] TASK =", repr(task))
    print(
    "[PHASE 6][DEBUG] TARGET =",
    repr(extract_requested_target(task))
)
    if has_explicit_scroll_down(task):

        latency = (
            time.perf_counter() -
            start
        ) * 1000

        return {
            "action": "scroll",
            "x": 0,
            "y": 0,
            "text": "",
            "amount": 600,
            "confidence": 0.99,
            "reason": "Explicit scroll-down task.",
            "vlm_latency_ms": round(
                latency,
                2
            )
        }

    if has_explicit_scroll_up(task):

        latency = (
            time.perf_counter() -
            start
        ) * 1000

        return {
            "action": "scroll",
            "x": 0,
            "y": 0,
            "text": "",
            "amount": -600,
            "confidence": 0.99,
            "reason": "Explicit scroll-up task.",
            "vlm_latency_ms": round(
                latency,
                2
            )
        }

    if is_type_task(task):

        value = extract_explicit_type_value(
            task
        )

        target = extract_requested_target(
            task
        )
        print(
    f"[PHASE 6][TARGET] "
    f"target='{target}' "
    f"is_editable={target in FIELD_ALIASES}"
)
        element, state = find_target_state(
            dom_elements,
            target,
            detections,
            require_input=True
        )

        if (
            element is not None
            and
            state is not None
            and
            not state["in_viewport"]
        ):

            return plan_scroll_to_target(
                element,
                task,
                start
            )

        if (
            element is not None
            and
            value is not None
        ):

            x, y = element_center(
                element
            )

            latency = (
                time.perf_counter() -
                start
            ) * 1000

            print(
                f"[FAST PLANNER] "
                f"type target={target or 'input'} "
                f"value_length={len(value)} "
                f"latency={latency:.2f} ms"
            )

            print(
                "[FAST] Action: type"
            )

            print(
                f"[FAST] Target: ({x}, {y})"
            )

            print(
                f"[FAST] Value length: "
                f"{len(value)}"
            )

            return {
                "action": "type",
                "x": x,
                "y": y,
                "text": value,
                "amount": 0,
                "confidence": 0.98,
                "reason": (
                    f"Matched '{target}' from safe DOM "
                    "metadata and used only the explicitly "
                    "provided task value."
                ),
                "vlm_latency_ms": round(
                    latency,
                    2
                )
            }

        latency = (
            time.perf_counter() -
            start
        ) * 1000

        print(
            "[FAST PLANNER] "
            "type task could not be safely resolved"
        )

        return {
            "action": "none",
            "x": 0,
            "y": 0,
            "text": "",
            "amount": 0,
            "confidence": 0.0,
            "reason": (
                f"Type task for target '{target or 'unknown'}' could not be matched "
                f"to a safe non-sensitive input among {len(dom_elements)} DOM elements."
            ),
            "vlm_latency_ms": round(
                latency,
                2
            )
        }

    target = extract_requested_target(
        task
    )

    if (
        "submit" in t
        and
        not target
    ):
        target = "submit"

    click_intent = (
        "click" in t
        or
        "press" in t
        or
        "select" in t
        or
        "submit" in t
    )

    if (
        click_intent
        and
        target
    ):

        # Phase 6:
        # Explicit editable-field targets are allowed through
        # the sensitive-field resolution path. Password,
        # credential, and OTP fields remain hard-blocked.

        is_editable_target = (
            target in FIELD_ALIASES
        )

        want_input = (
            target in FIELD_ALIASES and target != "submit"
        ) or any(
            word in t
            for word in ("field", "input", "textbox", "text box")
        )

        want_button = (
            target == "submit" or
            (not want_input and "button" in t)
        )

        element, state = find_target_state(
            dom_elements,
            target,
            detections,
            require_input=want_input,
            require_button=want_button
        )

        if (
            element is not None
            and
            state is not None
            and
            not state["in_viewport"]
        ):

            print(
                f"[FAST PLANNER] "
                f"Target '{target}' found but is "
                "outside viewport."
            )

            return plan_scroll_to_target(
                element,
                task,
                start
            )

        if element:

            x, y = element_center(
                element
            )

            score = score_element_for_target(
                element,
                target
            )

            latency = (
                time.perf_counter() -
                start
            ) * 1000

            confidence = min(
                0.98,
                max(
                    0.70,
                    0.60 +
                    score /
                    100.0
                )
            )

            print(
                f"[FAST PLANNER] "
                f"click target={target} "
                f"score={score:.1f} "
                f"latency={latency:.2f} ms"
            )

            print(
                "[FAST] Action: click"
            )

            print(
                f"[FAST] Target: ({x}, {y})"
            )

            print(
                f"[FAST] Confidence: "
                f"{confidence:.2f}"
            )

            return {
                "action": "click",
                "x": x,
                "y": y,
                "submitIntent": (
                    target == "submit"
                ),
                "text": "",
                "amount": 0,
                "confidence": round(
                    confidence,
                    2
                ),
                "reason": (
                    f"Matched '{target}' from safe DOM "
                    "metadata and confirmed the target "
                    "is in the current viewport."
                ),
                "vlm_latency_ms": round(
                    latency,
                    2
                )
            }

    if (
        "wait" in t
        or
        "pause" in t
    ):

        latency = (
            time.perf_counter() -
            start
        ) * 1000

        return {
            "action": "wait",
            "x": 0,
            "y": 0,
            "text": "",
            "amount": 1000,
            "confidence": 0.99,
            "reason": "Explicit wait task.",
            "vlm_latency_ms": round(
                latency,
                2
            )
        }

    latency = (
        time.perf_counter() -
        start
    ) * 1000

    print(
        "[FAST PLANNER] "
        "No safe action matched."
    )

    return {
        "action": "none",
        "x": 0,
        "y": 0,
        "text": "",
        "amount": 0,
        "confidence": 0.0,
        "reason": (
            "No safe action could be resolved from the "
            "task and safe DOM metadata."
        ),
        "vlm_latency_ms": round(
            latency,
            2
        )
    }


def extract_json(
    text: str
) -> Dict[str, Any]:

    text = text.strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    if "```" in text:

        parts = text.split("```")

        for part in parts:

            cleaned = part.strip()

            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()

            try:
                return json.loads(cleaned)
            except Exception:
                continue

    start = text.find("{")
    end = text.rfind("}")

    if (
        start != -1
        and
        end != -1
    ):

        candidate = text[
            start:
            end + 1
        ]

        try:
            return json.loads(candidate)
        except Exception:
            pass

    raise ValueError(
        "Could not parse JSON from VLM response: "
        f"{text[:500]}"
    )


def normalize_action(
    data: Dict[str, Any]
) -> Dict[str, Any]:

    action = (
        str(
            data.get(
                "action",
                "none"
            )
        )
        .lower()
        .strip()
    )

    allowed_actions = {
        "click",
        "type",
        "scroll",
        "wait",
        "none"
    }

    if action not in allowed_actions:
        action = "none"

    try:
        x = int(
            data.get(
                "x",
                0
            ) or 0
        )
    except Exception:
        x = 0

    try:
        y = int(
            data.get(
                "y",
                0
            ) or 0
        )
    except Exception:
        y = 0

    try:
        amount = int(
            data.get(
                "amount",
                0
            ) or 0
        )
    except Exception:
        amount = 0

    try:
        confidence = float(
            data.get(
                "confidence",
                0.0
            ) or 0.0
        )
    except Exception:
        confidence = 0.0

    return {
        "action": action,
        "x": x,
        "y": y,
        "submitIntent": bool(
            data.get(
                "submitIntent",
                False
            )
        ),
        "text": str(
            data.get(
                "text",
                ""
            ) or ""
        ),
        "amount": amount,
        "confidence": confidence,
        "reason": str(
            data.get(
                "reason",
                "No reason provided"
            )
        )
    }


def qwen_plan(
    screenshot_data_url: str,
    detections: List[Dict[str, Any]],
    page_url: str,
    dom_elements: List[Dict[str, Any]],
    task: str
) -> Dict[str, Any]:

    start_time = time.perf_counter()

    encoded_image = screenshot_data_url

    if "," in encoded_image:

        _, encoded_image = encoded_image.split(
            ",",
            1
        )

    print()
    print("==========================================")
    print("[VLM REQUEST]")
    print("==========================================")

    print(
        f"[VLM] Sanitized image size: "
        f"{len(encoded_image) / 1024:.1f} KB"
    )

    optimized_image = optimize_image(
        encoded_image
    )

    compact_dom = []

    for element in dom_elements[:30]:

        compact_dom.append(
            {
                "tag": element.get("tag"),
                "type": element.get("type"),
                "role": element.get("role"),
                "label": element.get("label"),
                "text": element.get("text"),
                "aria": element.get("aria"),
                "placeholder": element.get("placeholder"),
                "x": element.get("x"),
                "y": element.get("y"),
                "width": element.get("width"),
                "height": element.get("height"),
                "in_viewport": element.get("in_viewport"),
                "document_x": element.get("document_x"),
                "document_y": element.get("document_y"),
                "is_button": element.get("is_button")
            }
        )

    compact_detections = []

    for detection in detections[:20]:

        compact_detections.append(
            {
                "type": detection.get("type"),
                "x": detection.get("x"),
                "y": detection.get("y"),
                "width": detection.get("width"),
                "height": detection.get("height")
            }
        )

    user_prompt = f"""
Task:
{task}

Page:
{page_url}

Safe DOM elements:
{json.dumps(
    compact_dom,
    separators=(",", ":")
)}

Local privacy detections:
{json.dumps(
    compact_detections,
    separators=(",", ":")
)}

IMPORTANT:
- The screenshot is sanitized.
- Do not infer or reconstruct sensitive values.
- Safe DOM elements may have "in_viewport": false.
- If the requested target exists but is outside the current
  viewport, return a scroll action first.
- Do not click coordinates outside the current viewport.
- After scrolling, another sanitized perception cycle will occur.
- For type actions, use ONLY the explicitly quoted value in Task.

Choose the safest useful browser action.

Return ONLY JSON.
"""

    payload = {
        "model": MODEL,
        "messages": [
            {
                "role": "system",
                "content": SYSTEM_PROMPT
            },
            {
                "role": "user",
                "content": user_prompt,
                "images": [
                    optimized_image
                ]
            }
        ],
        "stream": False,
        "keep_alive": "10m",
        "options": {
            "temperature": 0,
            "num_ctx": 1024,
            "num_predict": 48
        }
    }

    print(
        "[VLM] Sending optimized image "
        "to Ollama..."
    )

    try:

        response = requests.post(
            OLLAMA_URL,
            json=payload,
            timeout=OLLAMA_TIMEOUT
        )

    except requests.exceptions.Timeout:

        elapsed = (
            time.perf_counter() -
            start_time
        ) * 1000

        raise RuntimeError(
            "Ollama vision inference timed out "
            f"after {elapsed / 1000:.1f} seconds."
        )

    except requests.exceptions.ConnectionError as exc:

        raise RuntimeError(
            "Cannot connect to Ollama at "
            "http://127.0.0.1:11434"
        ) from exc

    except Exception as exc:

        raise RuntimeError(
            f"Ollama request failed: {exc}"
        )

    if response.status_code != 200:

        raise RuntimeError(
            f"Ollama returned HTTP "
            f"{response.status_code}: "
            f"{response.text[:500]}"
        )

    try:

        ollama_data = response.json()

    except Exception as exc:

        raise RuntimeError(
            f"Invalid JSON returned by Ollama: {exc}"
        )

    content = (
        ollama_data
        .get("message", {})
        .get("content", "")
    )

    if not content:

        raise RuntimeError(
            "Ollama returned no model content."
        )

    print()
    print("==========================================")
    print("[VLM RAW RESPONSE]")
    print("==========================================")
    print(content)

    parsed = extract_json(content)

    action = normalize_action(
        parsed
    )

    elapsed = (
        time.perf_counter() -
        start_time
    ) * 1000

    print(
        f"[VLM] Action: "
        f"{action['action']}"
    )

    print(
        f"[VLM] Confidence: "
        f"{action['confidence']:.2f}"
    )

    print(
        f"[VLM] Total latency: "
        f"{elapsed:.0f} ms"
    )

    return {
        **action,
        "vlm_latency_ms": round(
            elapsed,
            2
        )
    }


def analyze_screenshot(
    screenshot_data_url: str,
    detections: list,
    page_url: str,
    dom_elements: list,
    task: str
) -> Dict[str, Any]:

    if not screenshot_data_url:
        raise ValueError(
            "No sanitized screenshot received."
        )

    task = normalize_text(
        task
    ) or (
        "Choose the safest useful action."
    )

    if VLM_MODE == "fast":

        return fast_plan(
            task=task,
            dom_elements=dom_elements or [],
            detections=detections or []
        )

    if VLM_MODE in (
        "qwen",
        "ollama",
        "vision"
    ):

        return qwen_plan(
            screenshot_data_url=screenshot_data_url,
            detections=detections or [],
            page_url=page_url or "",
            dom_elements=dom_elements or [],
            task=task
        )

    raise ValueError(
        f"Unsupported VLM_MODE: {VLM_MODE}. "
        "Use 'fast' or 'qwen'."
    )