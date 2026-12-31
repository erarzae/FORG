def clean_name(value: str) -> str:
    """Collapse whitespace and refuse an empty name."""
    name = " ".join(value.split())
    if not name:
        raise ValueError("A name is required.")
    return name
