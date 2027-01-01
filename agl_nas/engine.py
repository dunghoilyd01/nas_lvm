"""High-level headless AGL game management engine."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable

from .catalog import AglCatalogError, AglGame, fetch_catalog, find_agl_game
from .runner import AglLayout, AglRunner, AglRunnerError, game_data_dir_names

LogCallback = Callable[[str], None]

_SAFE_GAME_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_EDITION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class AglEngineError(RuntimeError):
    """Raised for validation, catalog, and game-management errors."""


@dataclass
class AglGameActionResult:
    game: AglGame
    had_pipeline: bool = False
    changed: bool = False
    pipeline_title: str = ""
    actions: list[str] | None = None
    edition: str | None = None
    data_dir: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "game": self.game.id,
            "title": self.game.title,
            "had_pipeline": self.had_pipeline,
            "changed": self.changed,
            "pipeline_title": self.pipeline_title,
            "actions": list(self.actions or []),
            "edition": self.edition,
            "data_dir": self.data_dir,
            "message": self.message,
        }


def normalize_game_spec(raw: str) -> tuple[str, str | None]:
    """Parse ``game`` or ``game:edition`` into ``(game, edition)``."""
    text = str(raw or "").strip()
    if not text:
        raise AglEngineError("AGL game name/id cannot be empty.")
    if ":" in text:
        game_id, edition = text.split(":", 1)
    else:
        game_id, edition = text, None
    game_id = game_id.strip()
    edition = edition.strip() if edition is not None else None
    if not game_id or not _SAFE_GAME_ID_RE.fullmatch(game_id):
        raise AglEngineError(f"Invalid AGL game identifier: {game_id!r}")
    if edition is not None:
        if not edition or not _SAFE_EDITION_RE.fullmatch(edition):
            raise AglEngineError(f"Invalid AGL game edition: {edition!r}")
    return game_id, edition


def _display_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit, divisor in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if value >= divisor:
            return f"{value / divisor:.2f} {unit}"
    return f"{int(value)} B"


class AglNasEngine:
    """Manage all AGL integration games on a mounted NAS AGL folder."""

    def __init__(
        self,
        root: Path,
        *,
        catalog: list[AglGame] | None = None,
        runner: AglRunner | None = None,
        repo_dir: Path | None = None,
        registry_url: str | None = None,
        log_cb: LogCallback | None = None,
    ) -> None:
        self.layout = AglLayout(Path(root))
        self._catalog = list(catalog) if catalog is not None else None
        self.runner = runner or AglRunner(self.layout, repo_dir=repo_dir)
        self.repo_dir = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parent.parent
        self.registry_url = registry_url
        self.log_cb = log_cb

    # ------------------------------------------------------------------
    # Logging / state / catalog helpers
    # ------------------------------------------------------------------

    def _log(self, message: str) -> None:
        if self.log_cb is not None:
            self.log_cb(str(message))

    def ensure_layout(self) -> None:
        self.layout.ensure()

    @property
    def catalog(self) -> list[AglGame]:
        if self._catalog is None:
            self._catalog = self.load_catalog()
        return self._catalog

    def load_catalog(self, *, force_refresh: bool = False) -> list[AglGame]:
        cache_dir: Path | None = self.layout.cache_dir
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            cache_dir = None if not cache_dir.exists() else cache_dir
        try:
            games = fetch_catalog(
                self.registry_url,
                cache_dir=cache_dir,
                force_refresh=force_refresh,
            )
        except AglCatalogError as exc:
            raise AglEngineError(str(exc)) from exc
        self._catalog = games
        return games

    def _read_state(self) -> dict[str, Any]:
        path = self.layout.state_file
        if not path.is_file():
            return {"format": 1, "games": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"format": 1, "games": {}}
        if not isinstance(data, dict) or not isinstance(data.get("games"), dict):
            return {"format": 1, "games": {}}
        return data

    def _write_state(self, data: dict[str, Any]) -> None:
        self.ensure_layout()
        path = self.layout.state_file
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)

    def _state_entry(self, game: AglGame) -> dict[str, Any] | None:
        entry = self._read_state()["games"].get(game.id)
        return entry if isinstance(entry, dict) else None

    def _record_installed(
        self,
        game: AglGame,
        *,
        edition: str | None,
        data_dir: str,
        pipeline_title: str = "",
    ) -> None:
        state = self._read_state()
        previous = state["games"].get(game.id) if isinstance(state["games"].get(game.id), dict) else {}
        state["games"][game.id] = {
            "id": game.id,
            "name": game.name,
            "title": game.title,
            "edition": edition if edition is not None else previous.get("edition") or "",
            "data_dir": data_dir or previous.get("data_dir") or "",
            "updated_at": time.time(),
            "last_pipeline": pipeline_title or previous.get("last_pipeline") or "",
        }
        self._write_state(state)

    def _remove_state_entry(self, game_id: str) -> None:
        state = self._read_state()
        if game_id in state["games"]:
            del state["games"][game_id]
            self._write_state(state)

    def resolve_game(self, target: str) -> AglGame:
        game = find_agl_game(self.catalog, target)
        if game is None:
            raise AglEngineError(
                f"Unknown AGL game {target!r}. Known games: "
                + ", ".join(g.id for g in self.catalog)
            )
        return game

    def _require_non_hoyo(self, game: AglGame) -> None:
        if game.hoyo_managed:
            biz = ", ".join(f"{k}={v}" for k, v in sorted(game.hoyo_biz.items()))
            raise AglEngineError(
                f"{game.title} is managed by the HoYoPlay updater/tab"
                + (f" ({biz})" if biz else "")
                + ". Install/update it from the HoYoPlay tab or hoyo_nas_updater.py."
            )

    def _candidate_data_dirs(self, game: AglGame) -> list[Path]:
        persistent = self.layout.persistent_dir
        if not persistent.is_dir():
            return []
        suffixes = {game_data_dir_names(game.name), game_data_dir_names(game.id)}
        found: list[Path] = []
        seen: set[Path] = set()
        for suffix in suffixes:
            if not suffix:
                continue
            for candidate in sorted(persistent.glob(f"*-{suffix}")):
                try:
                    if candidate.is_symlink() or not candidate.is_dir():
                        continue
                    resolved = candidate.resolve()
                    if persistent.resolve() not in resolved.parents:
                        continue
                except OSError:
                    continue
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(candidate)
        entry = self._state_entry(game)
        if entry and isinstance(entry.get("data_dir"), str):
            explicit = Path(entry["data_dir"])
            try:
                if explicit.is_dir() and not explicit.is_symlink():
                    resolved = explicit.resolve()
                    if persistent.resolve() in resolved.parents and resolved not in seen:
                        seen.add(resolved)
                        found.insert(0, explicit)
            except OSError:
                pass
        return found

    def _find_installed(self, game: AglGame) -> tuple[Path | None, dict[str, Any]]:
        entry = self._state_entry(game) or {}
        dirs = self._candidate_data_dirs(game)
        if not dirs:
            return None, entry
        # Prefer the explicitly recorded data dir when available.
        chosen = dirs[0]
        if entry.get("data_dir"):
            try:
                recorded = Path(str(entry["data_dir"]))
                for candidate in dirs:
                    if candidate.resolve() == recorded.resolve():
                        chosen = candidate
                        break
            except OSError:
                pass
        return chosen, entry

    def installed_games(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for game in self.catalog:
            if game.hoyo_managed:
                continue
            path, entry = self._find_installed(game)
            if path is None:
                continue
            out[game.id] = {
                "game": game,
                "installed": True,
                "data_dir": str(path),
                "edition": str(entry.get("edition") or ""),
                "updated_at": entry.get("updated_at"),
                "last_pipeline": str(entry.get("last_pipeline") or ""),
            }
        return out

    # ------------------------------------------------------------------
    # Status / install / sync / uninstall
    # ------------------------------------------------------------------

    def scan(self) -> list[dict[str, Any]]:
        installed = self.installed_games()
        rows: list[dict[str, Any]] = []
        for game in self.catalog:
            row = game.to_dict()
            info = installed.get(game.id)
            row["installed"] = bool(info)
            row["managed_by"] = "hoyo" if game.hoyo_managed else "agl"
            row["edition"] = info.get("edition") if info else ""
            row["data_dir"] = info.get("data_dir") if info else ""
            row["updated_at"] = info.get("updated_at") if info else None
            if game.hoyo_managed:
                row["status"] = "hoyo_managed"
            elif info:
                row["status"] = "installed"
            else:
                row["status"] = "available"
            rows.append(row)
        return rows

    def _progress_logger(self, game: AglGame) -> Callable[[dict[str, Any]], None]:
        def _on_event(event: dict[str, Any]) -> None:
            kind = str(event.get("event") or "")
            if kind == "action_start":
                idx = event.get("index")
                count = event.get("count")
                title = str(event.get("title") or "step")
                prefix = f"[{idx}/{count}] " if idx and count else ""
                self._log(f"[AGL] {game.title}: {prefix}{title}")
            elif kind == "action_skip":
                title = str(event.get("title") or "step")
                self._log(f"[AGL] {game.title}: skipped {title}")
            elif kind == "action_done":
                title = str(event.get("title") or "step")
                self._log(f"[AGL] {game.title}: finished {title}")
            elif kind == "progress":
                current = int(event.get("current") or 0)
                total = int(event.get("total") or 0)
                text = str(event.get("text") or "").strip()
                if total > 0:
                    self._log(
                        f"[PROGRESS] agl {current}/{total} game={game.id} name={game.title}"
                        + (f" detail={text}" if text else "")
                    )
                elif text:
                    self._log(f"[AGL] {game.title}: {text}")
            elif kind == "message":
                msg = str(event.get("message") or "").strip()
                if msg:
                    self._log(f"[AGL] {game.title}: {msg}")

        return _on_event

    def check_game(self, target: str, *, edition: str | None = None) -> AglGameActionResult:
        game = self.resolve_game(target)
        self._require_non_hoyo(game)
        self.ensure_layout()
        self._log(f"[AGL] Checking {game.title} ...")
        try:
            result = self.runner.check(
                package_url=game.package_url,
                game_name=game.name,
                package_output=game.package_output,
                edition=edition,
            )
        except AglRunnerError as exc:
            raise AglEngineError(str(exc)) from exc
        had = bool(result.get("had_pipeline"))
        pipeline = result.get("pipeline") if isinstance(result.get("pipeline"), dict) else {}
        action_titles = []
        if isinstance(pipeline.get("actions"), list):
            action_titles = [str(a) for a in pipeline.get("actions") or []]
        action = AglGameActionResult(
            game=game,
            had_pipeline=had,
            changed=False,
            pipeline_title=str(pipeline.get("title") or ""),
            actions=action_titles,
            edition=edition if edition is not None else None,
            data_dir=str(result.get("data_dir") or ""),
            message="update/install available" if had else "up to date",
        )
        return action

    def sync_game(
        self,
        target: str,
        *,
        edition: str | None = None,
        perform: bool = True,
    ) -> AglGameActionResult:
        game = self.resolve_game(target)
        self._require_non_hoyo(game)
        self.ensure_layout()
        if edition is not None:
            if not _SAFE_EDITION_RE.fullmatch(edition):
                raise AglEngineError(f"Invalid AGL edition: {edition!r}")
        self._log(
            f"[AGL] {'Installing/updating' if perform else 'Checking'} {game.title}"
            + (f" ({edition})" if edition else "")
            + " ..."
        )
        try:
            result = self.runner.sync(
                package_url=game.package_url,
                game_name=game.name,
                package_output=game.package_output,
                edition=edition,
                on_event=self._progress_logger(game),
                log_cb=self._log,
            )
        except AglRunnerError as exc:
            raise AglEngineError(str(exc)) from exc

        had = bool(result.get("had_pipeline"))
        pipeline_title = str(result.get("pipeline_title") or "")
        data_dir = str(result.get("data_dir") or "")
        chosen_edition = result.get("edition")
        if chosen_edition is None:
            chosen_edition = edition
        if had and perform:
            self._record_installed(
                game,
                edition=str(chosen_edition or "") or None,
                data_dir=data_dir,
                pipeline_title=pipeline_title,
            )
        elif data_dir and data_dir != "" and self._candidate_data_dirs(game):
            # Keep state metadata aligned if the game was already installed.
            self._record_installed(
                game,
                edition=str(chosen_edition or "") or None,
                data_dir=data_dir,
                pipeline_title=pipeline_title,
            )

        return AglGameActionResult(
            game=game,
            had_pipeline=had,
            changed=bool(had and perform),
            pipeline_title=pipeline_title,
            edition=str(chosen_edition) if chosen_edition else None,
            data_dir=data_dir,
            message="updated" if had and perform else ("up to date" if not had else "planned"),
        )

    def sync_installed(
        self,
        *,
        perform: bool = True,
        only: list[str] | None = None,
    ) -> list[AglGameActionResult]:
        installed = self.installed_games()
        only_set = {str(x).strip().lower() for x in (only or []) if str(x).strip()}
        results: list[AglGameActionResult] = []
        for game in self.catalog:
            if game.hoyo_managed:
                continue
            info = installed.get(game.id)
            if info is None:
                continue
            if only_set and game.id.lower() not in only_set and game.name.lower() not in only_set:
                continue
            edition = str(info.get("edition") or "") or None
            try:
                results.append(self.sync_game(game.id, edition=edition, perform=perform))
            except AglEngineError as exc:
                self._log(f"[AGL][ERROR] {game.title}: {exc}")
                results.append(
                    AglGameActionResult(
                        game=game,
                        changed=False,
                        edition=edition,
                        message=f"error: {exc}",
                    )
                )
        return results

    def uninstall_game(self, target: str) -> AglGameActionResult:
        game = self.resolve_game(target)
        self._require_non_hoyo(game)
        dirs = self._candidate_data_dirs(game)
        if not dirs:
            raise AglEngineError(f"{game.title} does not appear to be installed under {self.layout.persistent_dir}")
        persistent_root = self.layout.persistent_dir.resolve()
        removed: list[str] = []
        for path in dirs:
            try:
                if path.is_symlink():
                    raise AglEngineError(f"Refusing to remove symlinked game path: {path}")
                resolved = path.resolve()
                if persistent_root not in resolved.parents:
                    raise AglEngineError(f"Refusing to remove path outside AGL persistent root: {path}")
                shutil.rmtree(resolved)
                removed.append(str(path))
            except OSError as exc:
                raise AglEngineError(f"Failed to remove {path}: {exc}") from exc
        self._remove_state_entry(game.id)
        self._log(f"[AGL] Uninstalled {game.title}: {', '.join(removed)}")
        return AglGameActionResult(
            game=game,
            changed=True,
            message=f"removed {', '.join(removed)}",
        )

    def set_setting(self, target: str, property_name: str, value: Any) -> dict[str, Any]:
        game = self.resolve_game(target)
        self._require_non_hoyo(game)
        prop = str(property_name or "").strip()
        if not prop or any(ch.isspace() for ch in prop):
            raise AglEngineError(f"Invalid AGL setting name: {property_name!r}")
        self.ensure_layout()
        try:
            result = self.runner.set_setting(
                package_url=game.package_url,
                game_name=game.name,
                package_output=game.package_output,
                property_name=prop,
                value=value,
            )
        except AglRunnerError as exc:
            raise AglEngineError(str(exc)) from exc
        return result

    def installed_summary(self) -> list[dict[str, Any]]:
        installed = self.installed_games()
        rows: list[dict[str, Any]] = []
        for game_id, info in installed.items():
            game: AglGame = info["game"]
            path = Path(info["data_dir"])
            rows.append(
                {
                    "id": game.id,
                    "title": game.title,
                    "edition": info.get("edition") or "",
                    "path": str(path),
                    "updated_at": info.get("updated_at"),
                }
            )
        return rows
