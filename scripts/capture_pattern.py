#!/usr/bin/env python3
"""Capture the pattern currently running on an Oelo controller into patterns.py.

Workflow this supports
----------------------
1. Design and fine-tune a pattern with the official Oelo app, applied to zone 1.
2. Run this script. It calls ``GET http://<ip>/getController``, reads the zone 1
   block, and turns it into a ``pattern_commands`` entry in the same format as
   the existing entries in ``custom_components/oelo_lights_jlh/patterns.py``.
3. It asks for the display name (e.g. ``"Christmas: Candy Cane Glimmer"``),
   shows the generated line, and on confirmation inserts it into
   ``patterns.py`` at its alphabetical position.
4. Restart Home Assistant so the integration re-imports the pattern catalogue.

Only the standard library is used, so it runs with any Python 3.9+ without a
virtualenv.

Usage examples
--------------
    python scripts/capture_pattern.py
    python scripts/capture_pattern.py --name "Christmas: Candy Cane Glimmer"
    python scripts/capture_pattern.py --dry-run
    python scripts/capture_pattern.py --from-json saved_getController.json
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# Controller address used when --ip is not given. This is the controller on the
# maintainer's LAN; override it with --ip for any other installation.
DEFAULT_IP = "192.168.0.107"

# The zone whose data block is recorded. The app-based workflow always designs
# on zone 1, and the integration rewrites the zone number at runtime anyway
# (see _get_base_effect_url in light.py), so the source zone does not leak into
# the stored template.
SOURCE_ZONE = 1

# patterns.py lives at a fixed location relative to this script
# (<repo>/scripts/capture_pattern.py -> <repo>/custom_components/oelo_lights_jlh/).
DEFAULT_PATTERNS_FILE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "oelo_lights_jlh"
    / "patterns.py"
)

# The dict literal in patterns.py we read and amend.
DICT_NAME = "pattern_commands"

# HTTP timeout in seconds. The controller is on the LAN and normally answers in
# well under a second; 10 s matches the timeout the integration itself uses.
HTTP_TIMEOUT = 10


class CaptureError(Exception):
    """Raised for any problem that should stop the script with a clear message.

    Raising this, rather than calling sys.exit deep in helpers, keeps the
    helpers testable and leaves all exit handling in main().
    """


def fetch_controller_status(ip: str) -> list[dict]:
    """Fetch the per-zone status list from the controller's getController endpoint.

    Args:
        ip: IPv4 address (or hostname) of the Oelo controller, e.g. "192.168.0.107".

    Returns:
        The decoded JSON list with one dict per zone, for example::

            [
              {"num": 1, "enabled": true, "pattern": "river", "speed": 20,
               "gap": 0, "numberOfColors": 4, "other": 0, "rgbOrder": "GBR",
               "colorStr": "255&255&255&255&0&0&255&255&255&255&0&0",
               "direction": "R", ...},
              {"num": 2, ...}
            ]

    Raises:
        CaptureError: If the controller can't be reached, returns a non-2xx
            status, or returns something that isn't a JSON list.
    """
    url = f"http://{ip}/getController"
    try:
        # urlopen raises HTTPError for non-2xx responses, so reaching the body
        # read means the controller accepted the request.
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        # The controller answered but rejected the request, e.g. a firmware
        # that doesn't support this endpoint.
        raise CaptureError(f"Controller at {ip} returned HTTP {err.code} for {url}") from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        # Covers wrong IP, controller offline, or the PC not on the same LAN.
        raise CaptureError(f"Could not reach the controller at {url}: {err}") from err

    return parse_controller_json(raw, source=url)


def parse_controller_json(raw: str, source: str) -> list[dict]:
    """Decode a getController response body and check that it's a list of zones.

    Args:
        raw: The response body text (from the network or a saved file).
        source: Where the text came from, used only in error messages.

    Returns:
        The decoded list of zone dicts (same shape as fetch_controller_status).

    Raises:
        CaptureError: If the text isn't valid JSON or isn't a JSON list.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as err:
        raise CaptureError(f"Response from {source} is not valid JSON: {err}") from err

    # The integration's config flow uses this same check to tell a real Oelo
    # controller apart from some other web server at that address.
    if not isinstance(data, list):
        raise CaptureError(f"Expected a JSON list of zones from {source}, got {type(data).__name__}")
    return data


def find_zone(zones: list[dict], zone_num: int) -> dict:
    """Return the status block for one zone.

    Args:
        zones: Zone list as returned by fetch_controller_status.
        zone_num: The zone to pick (1-6).

    Returns:
        That zone's dict, e.g. ``{"num": 1, "pattern": "river", ...}``.

    Raises:
        CaptureError: If no block in the list has a matching ``num``.
    """
    # Match on the "num" field instead of using the list index, so the result
    # doesn't depend on the order the controller lists zones in.
    for zone in zones:
        if isinstance(zone, dict) and zone.get("num") == zone_num:
            return zone
    raise CaptureError(f"Zone {zone_num} was not found in the getController response")


def build_pattern_query(zone: dict) -> str:
    """Convert one zone's getController block into a patterns.py URL template.

    getController field  ->  setPattern parameter
      pattern            ->  patternType
      numberOfColors     ->  num_colors
      colorStr (a&b&c..) ->  colors (a,b,c,...,)  [trailing comma, as in the existing entries]
      direction          ->  direction
      speed              ->  speed
      gap                ->  gap
      other              ->  other
      (not reported)     ->  pause=0              [every existing entry uses 0]

    ``colorStr`` is copied verbatim and isn't re-ordered. Both ``colorStr`` and
    setPattern's ``colors`` are always in Red,Green,Blue order. ``rgbOrder``
    (e.g. "GBR") only describes the wiring of the LED strip's driver chip, which
    the controller handles internally, so it doesn't apply to API colour values.

    Args:
        zone: One zone dict, e.g.::

            {"num": 1, "pattern": "river", "speed": 20, "gap": 0,
             "numberOfColors": 4, "other": 0, "direction": "R",
             "colorStr": "255&255&255&255&0&0&255&255&255&255&0&0"}

    Returns:
        The relative URL template, e.g.::

            "setPattern?patternType=river&num_zones=1&zones={zone}&num_colors=4"
            "&colors=255,255,255,255,0,0,255,255,255,255,0,0,&direction=R"
            "&speed=20&gap=0&other=0&pause=0"

    Raises:
        CaptureError: If the zone is off, a field is missing or malformed, or
            the colour count doesn't agree with numberOfColors.
    """
    # Recording "off" would add an effect that turns the lights off, which is
    # almost certainly not what was intended, so refuse it.
    pattern_type = zone.get("pattern")
    if not pattern_type or pattern_type == "off":
        raise CaptureError(
            f"Zone {zone.get('num')} is off (pattern={pattern_type!r}). "
            "Apply the pattern to zone 1 in the Oelo app first."
        )

    # Fail early and clearly if the firmware ever renames or drops a field,
    # instead of silently writing a broken template.
    required = ("numberOfColors", "colorStr", "direction", "speed", "gap", "other")
    missing = [key for key in required if key not in zone]
    if missing:
        raise CaptureError(f"Zone block is missing field(s): {', '.join(missing)}")

    # Split "255&0&0&..." into integers and check each one is a valid channel
    # value. A bad value here would be sent straight to the controller later.
    try:
        channels = [int(part) for part in str(zone["colorStr"]).split("&") if part != ""]
    except ValueError as err:
        raise CaptureError(f"colorStr contains a non-numeric value: {zone['colorStr']!r}") from err
    if any(not 0 <= value <= 255 for value in channels):
        raise CaptureError(f"colorStr has a value outside 0-255: {zone['colorStr']!r}")

    # patterns.py rule (docs §6.3): num_colors must equal the number of RGB
    # triples. The integration only warns about a mismatch at runtime, so
    # enforce it here where it's cheap to fix.
    num_colors = int(zone["numberOfColors"])
    if num_colors < 1 or len(channels) != num_colors * 3:
        raise CaptureError(
            f"numberOfColors={num_colors} but colorStr has {len(channels)} values "
            f"(expected {num_colors * 3})"
        )

    # The trailing comma matches every existing template. The integration strips
    # it when it parses the template.
    colors = ",".join(str(value) for value in channels) + ","

    # Keep the parameter order the same as the existing entries, so new lines
    # look identical to the hand-written ones and diffs stay readable.
    return (
        f"setPattern?patternType={pattern_type}&num_zones=1&zones={{zone}}"
        f"&num_colors={num_colors}&colors={colors}"
        f"&direction={zone['direction']}&speed={int(zone['speed'])}"
        f"&gap={int(zone['gap'])}&other={int(zone['other'])}&pause=0"
    )


def format_entry_line(name: str, query: str) -> str:
    """Format one dict entry exactly like the existing lines in patterns.py.

    Args:
        name: Display name, e.g. "Christmas: Candy Cane Glimmer".
        query: URL template from build_pattern_query.

    Returns:
        The line without a line ending, e.g.::

            '    "Christmas: Candy Cane Glimmer" : "setPattern?...&pause=0",'
    """
    # Four-space indent, `"key" : "value",` with a space either side of the colon.
    # This is the house style used by every current entry.
    return f'    "{name}" : "{query}",'


def validate_name(name: str) -> str:
    """Clean up and check a pattern display name entered by the user.

    Args:
        name: Raw text typed at the prompt or passed with --name.

    Returns:
        The name with surrounding whitespace removed, e.g. "Halloween: Spooky River".

    Raises:
        CaptureError: If the name is empty or contains characters that would
            break the string literal written into patterns.py.
    """
    cleaned = name.strip()
    # An empty name can't be selected from HA's effect dropdown.
    if not cleaned:
        raise CaptureError("Pattern name cannot be empty")
    # The line is written as a plain double-quoted literal, so a quote or
    # backslash would corrupt patterns.py. Newlines would break the line format.
    if any(ch in cleaned for ch in ('"', "\\", "\n", "\r")):
        raise CaptureError('Pattern name must not contain double quotes, backslashes, or line breaks')
    return cleaned


def load_patterns(path: Path) -> tuple[str, dict[str, str]]:
    """Read patterns.py and parse its pattern_commands dict without importing it.

    The file is parsed with ``ast`` instead of being imported, so this script
    doesn't need Home Assistant installed and never runs code from the file.

    Args:
        path: Path to patterns.py.

    Returns:
        A tuple of (raw file text, parsed dict), e.g.::

            ("\"\"\"Patterns...\"\"\"\\r\\n\\r\\npattern_commands = {...",
             {"American Liberty: ...": "setPattern?...", ...})

    Raises:
        CaptureError: If the file is missing or doesn't contain a
            ``pattern_commands = {...}`` dict literal.
    """
    try:
        # newline="" keeps the file's own line endings (CRLF in this repo) so
        # the rewritten file has the same line endings as the original.
        with path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except OSError as err:
        raise CaptureError(f"Cannot read {path}: {err}") from err

    return text, extract_pattern_dict(text, source=str(path))


def extract_pattern_dict(text: str, source: str) -> dict[str, str]:
    """Parse Python source text and return its top-level pattern_commands dict.

    Used both to read the current file and to check the edited text before it's
    written, so both use exactly the same parsing.

    Args:
        text: Python source, i.e. the full contents of patterns.py.
        source: Label for error messages, e.g. a file path.

    Returns:
        The dict literal's value, e.g. {"Christmas: Candy Cane Glimmer": "setPattern?...", ...}.

    Raises:
        CaptureError: If the text isn't valid Python or has no
            ``pattern_commands = {...}`` literal.
    """
    try:
        tree = ast.parse(text, filename=source)
    except SyntaxError as err:
        raise CaptureError(f"{source} is not valid Python: {err}") from err

    # Walk the module's top-level statements to find the dict assignment.
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == DICT_NAME
        ):
            return ast.literal_eval(node.value)
    raise CaptureError(f"Could not find `{DICT_NAME} = {{...}}` in {source}")


def insert_entry(text: str, existing: dict[str, str], name: str, new_line: str) -> str:
    """Return the patterns.py text with new_line inserted in sorted position.

    Existing keys are in plain ordinal (case-sensitive) string order. HA shows
    effects in dict insertion order, so the new entry goes before the first
    existing key that sorts after it. If no key does, it goes just before the
    closing brace.

    Args:
        text: Current contents of patterns.py.
        existing: The parsed pattern_commands dict (used to locate entry lines).
        name: The new key (already validated and confirmed unique).
        new_line: The formatted entry line, without a line ending.

    Returns:
        The updated file text, using the file's existing line endings.

    Raises:
        CaptureError: If the dict's entry lines or closing brace can't be located.
    """
    # Match the file's line endings so we don't produce a mixed CRLF/LF file.
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)

    # Find the line index where the dict opens. Searching starts there so a
    # docstring or comment above it can't be mistaken for an entry.
    try:
        start = next(i for i, line in enumerate(lines) if line.lstrip().startswith(f"{DICT_NAME} ="))
    except StopIteration as err:
        raise CaptureError(f"Could not locate the `{DICT_NAME} =` line") from err

    # Default insertion point: the dict's closing brace (a line that is just "}").
    insert_at = None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped == "}":
            insert_at = i
            break
        # An entry line starts with a quoted key. Pull the key out and compare.
        # Only keys we know exist in the parsed dict are considered, so a
        # wrapped or odd-looking line can't confuse the ordering.
        if stripped.startswith('"'):
            key = stripped[1:].split('"', 1)[0]
            if key in existing and key > name:
                insert_at = i
                break
    if insert_at is None:
        raise CaptureError(f"Could not find the closing brace of `{DICT_NAME}`")

    lines.insert(insert_at, new_line)
    return newline.join(lines)


def write_atomically(path: Path, text: str) -> None:
    """Replace a file's contents so it's never left half-written.

    Writes to a temporary file in the same directory, then swaps it into place
    with os.replace. If anything fails partway, the original patterns.py is
    left untouched.

    Args:
        path: The file to replace (patterns.py).
        text: The complete new contents.

    Returns:
        None.
    """
    # The temp file must be on the same filesystem as the target for
    # os.replace to be an atomic rename.
    fd, tmp_name = tempfile.mkstemp(prefix=".patterns-", suffix=".tmp", dir=path.parent)
    try:
        # newline="" writes the text exactly as given, keeping CRLF intact.
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        # Clean up the stray temp file on any failure, including Ctrl+C, then
        # re-raise so the caller still sees the error.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ask(prompt: str) -> str:
    """Read one line from the user, treating end-of-input as a cancel.

    Args:
        prompt: Text shown before the cursor, e.g. "Pattern name: ".

    Returns:
        The typed text (may be empty).

    Raises:
        CaptureError: If stdin is closed (piped input ran out or Ctrl+Z/Ctrl+D).
    """
    try:
        return input(prompt)
    except EOFError as err:
        raise CaptureError("No input available; cancelled") from err


def confirm(prompt: str) -> bool:
    """Ask a yes/no question. Anything other than y/yes counts as no.

    Args:
        prompt: The question, e.g. "Add this pattern to patterns.py? [y/N] ".

    Returns:
        True only for an explicit "y" or "yes" (any case).
    """
    # Defaulting to "no" means an accidental Enter never edits the file.
    return ask(prompt).strip().lower() in ("y", "yes")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Define and parse the command-line options.

    Args:
        argv: Argument list without the program name, or None for sys.argv[1:].
            Example: ["--name", "Halloween: Spooky River", "--dry-run"].

    Returns:
        A Namespace with fields ip, name, file, from_json, dry_run, yes, e.g.
        Namespace(ip="192.168.0.107", name=None, file=Path(...), from_json=None,
        dry_run=False, yes=False).
    """
    parser = argparse.ArgumentParser(
        description="Record the pattern currently running on Oelo zone 1 into patterns.py.",
    )
    parser.add_argument("--ip", default=DEFAULT_IP, help=f"Controller IP address (default: {DEFAULT_IP})")
    parser.add_argument("--name", help='Pattern display name, e.g. "Christmas: Candy Cane Glimmer". Prompted for if omitted.')
    parser.add_argument("--file", type=Path, default=DEFAULT_PATTERNS_FILE, help="Path to patterns.py (default: the integration's copy)")
    parser.add_argument("--from-json", type=Path, metavar="PATH", help="Read a saved getController JSON response instead of calling the controller")
    parser.add_argument("--dry-run", action="store_true", help="Print the generated line without changing patterns.py")
    parser.add_argument("--yes", "-y", action="store_true", help="Skip the final confirmation prompt")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the capture workflow: fetch, convert, name, check, insert.

    Args:
        argv: Command-line arguments (see parse_args), or None to use sys.argv.

    Returns:
        A process exit code: 0 on success, a dry run, or a cancel by the user;
        1 on any error.
    """
    args = parse_args(argv)
    try:
        # Step 1: get the zone list, either live from the controller or from a
        # saved response (useful offline, or to re-record an older capture).
        if args.from_json:
            try:
                raw = args.from_json.read_text(encoding="utf-8-sig")
            except OSError as err:
                raise CaptureError(f"Cannot read {args.from_json}: {err}") from err
            zones = parse_controller_json(raw, source=str(args.from_json))
        else:
            print(f"Reading zone status from http://{args.ip}/getController ...")
            zones = fetch_controller_status(args.ip)

        # Step 2: convert the zone 1 block into a template and show what was
        # captured, so the user can check it's the pattern they expect.
        zone = find_zone(zones, SOURCE_ZONE)
        query = build_pattern_query(zone)
        print(
            f"\nZone {SOURCE_ZONE} ({zone.get('name', 'unnamed')}): "
            f"{zone['pattern']}, {zone['numberOfColors']} colour(s), "
            f"speed {zone['speed']}, direction {zone['direction']}"
        )

        # Step 3: load the current catalogue so we can check for duplicates
        # before asking for a name.
        text, existing = load_patterns(args.file)

        # Warn if this exact pattern is already recorded under another name. It
        # isn't an error, since the same pattern may deliberately appear in two
        # categories, but it's usually a mistake.
        duplicates = [key for key, value in existing.items() if value == query]
        if duplicates:
            print(f"\nNote: identical pattern already exists as: {', '.join(duplicates)}")

        # Step 4: get the display name and make sure it doesn't overwrite an
        # existing entry. Renaming or replacing entries breaks automations that
        # reference them (docs §6.3), so overwriting isn't offered.
        name = validate_name(args.name if args.name is not None else ask('\nPattern name (e.g. "Christmas: Candy Cane Glimmer"): '))
        if name in existing:
            raise CaptureError(f'A pattern named "{name}" already exists in {args.file}; choose another name')
        # The "Category: Name" form isn't required by the code, but every
        # existing entry uses it, and it groups the effect list in HA.
        if ": " not in name:
            print('Warning: existing names use "Category: Name"; this one has no category.')

        new_line = format_entry_line(name, query)
        print(f"\n{new_line}\n")

        # A dry run stops here, so the line can be inspected or copied by hand.
        if args.dry_run:
            print("Dry run: patterns.py not modified.")
            return 0

        if not args.yes and not confirm(f"Add this pattern to {args.file}? [y/N] "):
            print("Cancelled: patterns.py not modified.")
            return 0

        # Step 5: insert the line and check the result before writing it. Parsing
        # the new text proves it's still valid Python, and that exactly one
        # entry was added with the expected value.
        new_text = insert_entry(text, existing, name, new_line)
        updated = extract_pattern_dict(new_text, source="updated patterns.py")
        if updated.get(name) != query or len(updated) != len(existing) + 1:
            raise CaptureError("Self-check failed after inserting the entry; patterns.py not modified")

        write_atomically(args.file, new_text)
        print(f'Added "{name}" to {args.file} ({len(updated)} patterns). Restart Home Assistant to load it.')
        return 0

    except CaptureError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # Ctrl+C at a prompt: exit quietly. Nothing has been written at that point.
        print("\nCancelled.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
