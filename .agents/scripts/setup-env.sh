#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
GRADLE_VERSION="8.10.2"
LOCAL_OPT="$HOME/.local/opt"
LOCAL_BIN="$HOME/.local/bin"
GRADLE_DIR="$LOCAL_OPT/gradle-${GRADLE_VERSION}"

TMP_DIR=""
cleanup() {
  if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

echo "==> Checking base tools for ai-groupchat"
python3 -c 'import sys; assert sys.version_info >= (3, 9), sys.version'
echo "    python3: $(python3 --version 2>&1)"

if ! command -v node >/dev/null 2>&1; then
  echo "ERROR: node is required for JS renderer checks in tests/" >&2
  exit 1
fi
echo "    node: $(node --version 2>&1)"

if ! command -v flock >/dev/null 2>&1; then
  echo "ERROR: flock (util-linux) is required by launch.sh" >&2
  exit 1
fi
echo "    flock: $(command -v flock)"

if ! command -v pytest >/dev/null 2>&1; then
  echo "==> Installing pytest"
  if ! python3 -m pip install --user --no-input --quiet pytest 2>/dev/null; then
    python3 -m pip install --user --break-system-packages --no-input --quiet pytest
  fi
fi
echo "    pytest: $(pytest --version 2>&1 | head -n 1)"

echo "==> Ensuring Gradle ${GRADLE_VERSION} (matches .github/workflows/android.yml)"
if [ ! -x "$GRADLE_DIR/bin/gradle" ]; then
  TMP_DIR="$(mktemp -d)"
  DIST_URL="https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip"
  SHA_URL="${DIST_URL}.sha256"

  curl -fsSL --retry 3 -o "$TMP_DIR/gradle.zip" "$DIST_URL"
  curl -fsSL --retry 3 -o "$TMP_DIR/gradle.zip.sha256" "$SHA_URL"
  EXPECTED_SHA="$(tr -d '[:space:]' < "$TMP_DIR/gradle.zip.sha256")"
  printf '%s  %s\n' "$EXPECTED_SHA" "$TMP_DIR/gradle.zip" | sha256sum -c -

  if command -v unzip >/dev/null 2>&1; then
    unzip -q "$TMP_DIR/gradle.zip" -d "$TMP_DIR/extract"
  else
    python3 -m zipfile -e "$TMP_DIR/gradle.zip" "$TMP_DIR/extract"
  fi

  chmod +x "$TMP_DIR/extract/gradle-${GRADLE_VERSION}/bin/gradle"
  mkdir -p "$LOCAL_OPT"
  rm -rf "$GRADLE_DIR"
  mv "$TMP_DIR/extract/gradle-${GRADLE_VERSION}" "$GRADLE_DIR"
fi

mkdir -p "$LOCAL_BIN"
ln -sfn "$GRADLE_DIR/bin/gradle" "$LOCAL_BIN/gradle"

if [ "${AIGC_DISABLE_MAVEN_MIRROR:-0}" != "1" ]; then
  echo "==> Configuring Gradle Maven Central mirror (~/.gradle/init.d/maven-central-mirror.gradle)"
  mkdir -p "$HOME/.gradle/init.d"
  cat <<'EOF' > "$HOME/.gradle/init.d/maven-central-mirror.gradle"
import org.gradle.api.artifacts.repositories.ArtifactRepository
import org.gradle.api.artifacts.repositories.MavenArtifactRepository

def mirrorUrl = "https://maven-central.storage-download.googleapis.com/maven2/"

def rewriteMavenCentral = { ArtifactRepository repo ->
    if (repo instanceof MavenArtifactRepository && repo.url != null) {
        def u = repo.url.toString()
        if (u.startsWith("https://repo.maven.apache.org/maven2") ||
            u.startsWith("https://repo1.maven.org/maven2") ||
            u.startsWith("http://repo.maven.apache.org/maven2") ||
            u.startsWith("http://repo1.maven.org/maven2")) {
            repo.setUrl(mirrorUrl)
        }
    }
}

gradle.settingsEvaluated { settings ->
    settings.pluginManagement.repositories.all(rewriteMavenCentral)
    settings.dependencyResolutionManagement.repositories.all(rewriteMavenCentral)
}

gradle.allprojects { proj ->
    proj.buildscript.repositories.all(rewriteMavenCentral)
}
EOF
fi

echo "==> Persisting PATH and Android SDK exports in ~/.bashrc"
touch "$HOME/.bashrc"
sed -i '/case \$- in/,/esac/d' "$HOME/.bashrc" 2>/dev/null || true

PATH_EXPORT='export PATH="$HOME/.local/bin:$PATH"'
grep -qxF "$PATH_EXPORT" "$HOME/.bashrc" || printf '\n%s\n' "$PATH_EXPORT" >> "$HOME/.bashrc"
export PATH="$LOCAL_BIN:$PATH"

if [ -d /opt/android-sdk ]; then
  ANDROID_EXPORT='export ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"'
  grep -qxF "$ANDROID_EXPORT" "$HOME/.bashrc" || printf '%s\n' "$ANDROID_EXPORT" >> "$HOME/.bashrc"
  export ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"
fi

echo "==> Linking repo workflow skill into ~/.agents/skills/"
SKILL_SRC="$REPO_ROOT/.agents/skills/ai-groupchat-workflow"
SKILL_DST="$HOME/.agents/skills/ai-groupchat-workflow"
if [ -f "$SKILL_SRC/SKILL.md" ]; then
  mkdir -p "$HOME/.agents/skills"
  if [ -d "$SKILL_DST" ] && [ ! -L "$SKILL_DST" ]; then
    rm -rf "$SKILL_DST"
  fi
  ln -sfn "$SKILL_SRC" "$SKILL_DST"
fi

echo "==> Verifying installed environment"
GRADLE_OUT="$("$LOCAL_BIN/gradle" --version)"
if ! printf '%s\n' "$GRADLE_OUT" | grep -q "Gradle ${GRADLE_VERSION}"; then
  echo "ERROR: Expected Gradle ${GRADLE_VERSION} at $LOCAL_BIN/gradle" >&2
  printf '%s\n' "$GRADLE_OUT" >&2
  exit 1
fi

echo "    gradle: $("$LOCAL_BIN/gradle" --version | awk '/^Gradle /{print $0}') ($LOCAL_BIN/gradle)"
echo "    ANDROID_HOME: ${ANDROID_HOME:-unset}"
if [ -L "$SKILL_DST" ] && [ -f "$SKILL_DST/SKILL.md" ]; then
  echo "    skill: $SKILL_DST -> $(readlink -f "$SKILL_DST")"
fi
echo "Environment setup complete."
