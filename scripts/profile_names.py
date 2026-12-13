"""Validate and discover canonical Hermes profile names."""
# Copyright (c) 2026

import re


LOCAL_SOUL = ".workflow-local-soul"
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def profile_name(value):
    if not isinstance(value, str) or not PROFILE_NAME.fullmatch(value):
        raise ValueError(f"Invalid Hermes profile name {value!r}. Use up to 64 lowercase letters, digits, hyphens or underscores")
    return value


def profile_directory(home, profile):
    profile = profile_name(profile)
    return home if profile == "default" else home / "profiles" / profile


def installed_profile_names(home):
    default = ("default",) if (home / "config.yaml").is_file() else ()
    profiles = home / "profiles"
    if not profiles.is_dir() or profiles.is_symlink():
        return default
    return tuple(sorted((*default, *(
        entry.name for entry in profiles.iterdir()
        if entry.name != "default" and PROFILE_NAME.fullmatch(entry.name)
        and not entry.is_symlink() and (entry / "config.yaml").is_file()
    ))))
