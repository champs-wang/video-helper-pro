"""AI analysis style presets.

The style is a user-facing preference (academic / casual / key points / balanced)
that tunes the tone and emphasis of LLM-generated analysis artifacts:
chunk summaries, content blocks/highlights, and mindmaps.

Style values are persisted in app_settings under key "analysis_style".
Unknown / empty values fall back to "balanced" (no extra instruction).
"""

from __future__ import annotations

BALANCED = "balanced"
ACADEMIC = "academic"
CASUAL = "casual"
KEY_POINTS = "key_points"
CUSTOM = "custom"

DEFAULT_STYLE = BALANCED

VALID_STYLES: tuple[str, ...] = (BALANCED, ACADEMIC, CASUAL, KEY_POINTS, CUSTOM)

# English instructions injected into LLM system prompts. Keep them concise so
# they compose with the existing schema-focused prompts.
_STYLE_INSTRUCTIONS: dict[str, str] = {
    BALANCED: (
        "Analysis style: balanced learning notes. Be clear, well-structured, and neutral in tone."
    ),
    ACADEMIC: (
        "Analysis style: academic. Use precise, formal language; prefer precise terminology "
        "and structured, rigorous explanations suitable for scholarly study."
    ),
    CASUAL: (
        "Analysis style: casual and approachable. Use plain everyday language, short sentences, "
        "and friendly analogies so a beginner can follow easily."
    ),
    KEY_POINTS: (
        "Analysis style: key-point extraction. Prioritize the most important takeaways; keep "
        "notes concise and scannable, omit secondary detail and fluff."
    ),
}


def normalize_style(style: str | None) -> str:
    """Return a known style id, falling back to balanced for unknown values."""
    if style is None:
        return DEFAULT_STYLE
    s = str(style).strip().lower()
    return s if s in VALID_STYLES else DEFAULT_STYLE


def style_instruction(style: str | None, custom_prompt: str | None = None) -> str:
    """Return the English instruction fragment for a style ('' when balanced).

    For the custom style, the user-provided prompt is used verbatim; an empty
    custom prompt falls back to '' so no meaningless instruction is injected.
    """
    key = normalize_style(style)
    if key == DEFAULT_STYLE:
        return ""
    if key == CUSTOM:
        if custom_prompt is None:
            return ""
        p = str(custom_prompt).strip()
        return p if p else ""
    return _STYLE_INSTRUCTIONS[key]


def style_prefix(style: str | None, custom_prompt: str | None = None) -> str:
    """Return a leading sentence fragment suitable for appending to system prompts."""
    instr = style_instruction(style, custom_prompt)
    if not instr:
        return ""
    return " " + instr
