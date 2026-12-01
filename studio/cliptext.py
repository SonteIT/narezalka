"""The text that goes with a clip: its description and hashtags, as the clip card and downloads show it."""


def caption(clip: dict, creator: dict | None = None) -> str:
    """Join the description and hashtags, without repeating tags the AI already wrote.

    A description the person wrote themselves stays as it is; one that already ends with its
    hashtags does not get them twice. An optional footer from the creator is appended last."""
    creator = creator or {}
    tags = "" if clip.get("fixed_description") or clip.get("hashtags_in_description") else " ".join(
        "#" + h for h in clip.get("hashtags", []))
    return "\n\n".join(x for x in (clip.get("description", ""), tags, creator.get("post_footer", "")) if x)
