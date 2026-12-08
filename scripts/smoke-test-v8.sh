#!/usr/bin/env bash
set -euo pipefail

# Run from the extracted SDK directory after linking bin/hello-world.
version=$1
shift
actual_version=$("$@" bin/d8 -e 'print(version())')
if [[ "$actual_version" != "$version" ]]; then
  printf 'Expected V8 %s, got %s\n' "$version" "$actual_version" >&2
  exit 1
fi
"$@" bin/d8 -e '
    if (6 * 7 !== 42 || new Intl.NumberFormat("en-US").format(1234.5) !== "1,234.5") {
      throw new Error("JavaScript or ICU smoke test failed");
    }
    print("JavaScript and ICU smoke test passed");
'
hello=$("$@" bin/hello-world)
grep -Fx 'Hello, World!' <<< "$hello"
grep -Fx '3 + 4 = 7' <<< "$hello"
