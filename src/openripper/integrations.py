"""Durable handoff stages stored with job events, independent of rip success."""

import asyncio
import hashlib
from collections import Counter
from pathlib import Path

from .arr import ArrClient, ArrConfig, ArrError, normalized_title, series_title_matches
from .episodes import validate_assignments

COMMAND_POLL_TIMEOUT_SECONDS = 1200.0
COMMAND_POLL_INTERVAL_SECONDS = 5.0


def handoff_state(job: dict) -> dict:
    latest = job.get("latest_handoff_event")
    if isinstance(latest, dict) and latest:
        if latest.get("integration"):
            return latest
        details = latest.get("details")
        if isinstance(details, dict) and details.get("integration"):
            return details
    for event in job.get("events", []):
        if isinstance(event, dict):
            details = event.get("details")
            if isinstance(details, dict) and details.get("integration"):
                return details
    return {}


class Handoffs:
    def __init__(self, settings, database, broadcast):
        self.settings, self.database, self.broadcast = settings, database, broadcast
        self.tasks: dict[str, asyncio.Task] = {}

    def config(self, provider):
        return ArrConfig(**self.settings.integrations.get(provider, {}))

    def client(self, provider):
        config = self.config(provider)
        if not config.enabled:
            raise ArrError(f"Enable {provider.title()} in settings first")
        return ArrClient(provider, config)

    async def record(self, job_id, state, message):
        state["message"] = message
        self.database.add_event(
            f"Library handoff: {message}",
            job_id=job_id,
            level="warning"
            if state["status"] in {"failed", "uncertain", "needs_match"}
            else "info",
            details=state.copy(),
        )
        await self.broadcast()

    async def start(self, job_id, provider, target_id=None, selections=None):
        if self.settings.simulate:
            raise ArrError("Simulation files cannot be sent to a media library")
        job = self.database.job_detail(job_id)
        if not job or job["status"] != "complete":
            raise ArrError("Only completed rips can be sent for naming")
        previous = handoff_state(job)
        if job_id in self.tasks or previous.get("status") in {
            "running",
            "waiting",
            "complete",
            "uncertain",
        }:
            raise ArrError(
                "This handoff is already running, finished, or needs its server activity checked"
            )
        client = self.client(provider)
        state = {
            "integration": provider,
            "status": "running",
            "phase": "prepare",
            "target_id": target_id,
            "selections": selections,
            "server": hashlib.sha256(client.config.url.encode()).hexdigest(),
        }
        await self.record(job_id, state, "Matching finished files")
        self.launch(job_id, state)

    def launch(self, job_id, state):
        task = asyncio.create_task(self.run(job_id, state))
        self.tasks[job_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(job_id, None))

    async def stop(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def resume(self):
        rows = self.database.fetchall(
            "SELECT DISTINCT job_id FROM events WHERE message LIKE 'Library handoff:%'"
        )
        for row in rows:
            job = self.database.job_detail(row["job_id"])
            state = handoff_state(job or {})
            if state.get("status") in {"running", "waiting"}:
                if state.get("phase") == "sending":
                    state["status"] = "uncertain"
                    await self.record(
                        row["job_id"],
                        state,
                        "Restarted during submission. Check the server activity "
                        "before any manual import",
                    )
                else:
                    self.launch(row["job_id"], state)

    async def check(self, job_id):
        state = handoff_state(self.database.job_detail(job_id) or {})
        if state.get("status") != "waiting" or job_id in self.tasks:
            raise ArrError("This job has no paused naming status check")
        self.launch(job_id, state)

    async def auto(self, job_id):
        if self.settings.simulate:
            return
        job = self.database.job_detail(job_id)
        provider = "sonarr" if job["media_type"] == "tv" else "radarr"
        if self.config(provider).enabled:
            try:
                await self.start(job_id, provider)
            except ArrError:
                # A saved rip stays complete even if its independent handoff cannot start.
                self.database.add_event(
                    "Naming handoff could not start; use Process names",
                    job_id=job_id,
                    level="warning",
                )

    async def files(self, client, target_id):
        route = "moviefile" if client.provider == "radarr" else "episodefile"
        result = await client.request("GET", route, params={f"{client.kind}Id": target_id})
        if not isinstance(result, list) or any(
            not isinstance(item, dict) or type(item.get("id")) is not int for item in result
        ):
            raise ArrError("The server returned an invalid file list")
        return result

    async def send(self, job_id, state, client, command, next_phase):
        state["phase"] = "sending"
        await self.record(job_id, state, "Submitting naming work to the server")
        command_id = await client.command(command)
        state.update(command_id=command_id, phase=next_phase)
        await self.record(
            job_id,
            state,
            "Importing files" if next_phase == "import" else "Applying the server's naming rules",
        )

    async def run(self, job_id, state):
        try:
            if state["status"] == "waiting":
                state["status"] = "running"
                await self.record(job_id, state, "Checking the existing naming task")
            client = self.client(state["integration"])
            if hashlib.sha256(client.config.url.encode()).hexdigest() != state["server"]:
                raise ArrError(
                    "Server URL changed. Restore the original server to check this handoff"
                )
            job = self.database.job_detail(job_id)
            if state["phase"] == "prepare":
                if not state["target_id"]:
                    title_key = normalized_title(job["title"])
                    matches = [
                        m
                        for m in await client.library()
                        if (
                            series_title_matches(m, {title_key}, job.get("year"))
                            if client.provider == "sonarr"
                            else (
                                isinstance(m.get("title"), str)
                                and normalized_title(m["title"]) == title_key
                                and (not job.get("year") or m.get("year") == job["year"])
                            )
                        )
                    ]
                    if len(matches) != 1 or (
                        client.provider == "sonarr" and not job.get("episode_assignments")
                    ):
                        state["status"] = "needs_match"
                        await self.record(
                            job_id,
                            state,
                            "Choose the existing movie or show and confirm its "
                            "files in Process names",
                        )
                        return
                    target_id = matches[0].get("id")
                    if type(target_id) is not int:
                        raise ArrError("The server returned an invalid library entry")
                    state["target_id"] = target_id
                    selected = [t for t in job["titles"] if t["selected"] and t["ripped_path"]]
                    if not selected:
                        raise ArrError("No finished files were found")
                    if client.provider == "sonarr":
                        assignments = validate_assignments(
                            job["titles"], job["episode_assignments"]
                        )
                        catalog = await client.request(
                            "GET", "episode", params={"seriesId": state["target_id"]}
                        )
                        if not isinstance(catalog, list):
                            raise ArrError("The server returned an invalid episode list")
                        selections = []
                        for title_id, assignment in assignments.items():
                            ids = []
                            for number in range(
                                assignment["episode"], assignment["episode_end"] + 1
                            ):
                                found = [
                                    e["id"]
                                    for e in catalog
                                    if isinstance(e, dict)
                                    and type(e.get("id")) is int
                                    and e.get("seasonNumber") == assignment["season"]
                                    and e.get("episodeNumber") == number
                                ]
                                if len(found) != 1:
                                    raise ArrError(
                                        "A confirmed episode was not found uniquely in Sonarr"
                                    )
                                ids.extend(found)
                            selections.append({"title_id": title_id, "episode_ids": ids})
                        state["selections"] = selections
                    else:
                        main = max(selected, key=lambda t: t["duration_seconds"])
                        state["selections"] = [{"title_id": main["id"], "episode_ids": []}]
                plan = await client.prepare(job, state["target_id"], state["selections"])
                state["title"] = plan["title"]
                selected_ids = {s["title_id"] for s in state["selections"]}
                state["sizes"] = [
                    Path(t["ripped_path"]).stat().st_size
                    for t in job["titles"]
                    if t["id"] in selected_ids
                ]
                state["before_ids"] = [
                    f["id"] for f in await self.files(client, state["target_id"])
                ]
                await self.send(
                    job_id,
                    state,
                    client,
                    {"name": "ManualImport", "importMode": "copy", "files": plan["files"]},
                    "import",
                )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + COMMAND_POLL_TIMEOUT_SECONDS
            while True:
                try:
                    command = await client.request("GET", f"command/{state['command_id']}")
                except ArrError:
                    state["status"] = "waiting"
                    await self.record(
                        job_id,
                        state,
                        "Cannot check the server. Restore the connection, then "
                        "check naming status; no import will be sent again",
                    )
                    return
                if not isinstance(command, dict):
                    raise ArrError("The server returned an invalid command status")
                status = command.get("status")
                if status in {"failed", "aborted", "cancelled", "orphaned"}:
                    raise ArrError(
                        "The server could not finish the naming task. Check its "
                        "activity and import "
                        "warnings"
                    )
                if status != "completed":
                    if loop.time() >= deadline:
                        state["status"] = "waiting"
                        await self.record(
                            job_id,
                            state,
                            "The server is still working on this naming task. "
                            "Check its activity, then check naming status",
                        )
                        return
                    await asyncio.sleep(COMMAND_POLL_INTERVAL_SECONDS)
                    continue
                try:
                    files = await self.files(client, state["target_id"])
                except ArrError:
                    state["status"] = "waiting"
                    await self.record(
                        job_id,
                        state,
                        "Cannot verify library files. Restore the connection, "
                        "then check naming status",
                    )
                    return
                if state["phase"] == "import":
                    imported = [f for f in files if f["id"] not in state["before_ids"]]
                    if len(imported) != len(state["selections"]):
                        raise ArrError(
                            "Import command finished, but the expected new files "
                            "were not confirmed. "
                            "Check the server's import results"
                        )
                    if Counter(f.get("size") for f in imported) != Counter(state["sizes"]):
                        raise ArrError(
                            "New library files do not match the copied file sizes. "
                            "Check the server "
                            "before renaming"
                        )
                    if client.provider == "sonarr":
                        try:
                            episodes = await client.request(
                                "GET", "episode", params={"seriesId": state["target_id"]}
                            )
                        except ArrError:
                            state["status"] = "waiting"
                            await self.record(
                                job_id,
                                state,
                                "Cannot verify imported episodes. Restore the connection, "
                                "then check naming status",
                            )
                            return
                        if not isinstance(episodes, list):
                            raise ArrError("The server returned an invalid episode list")
                        expected = {e for s in state["selections"] for e in s["episode_ids"]}
                        imported_ids = {f["id"] for f in imported}
                        episode_files = {
                            e.get("id"): e.get("episodeFileId")
                            for e in episodes
                            if isinstance(e, dict) and e.get("id") in expected
                        }
                        if (
                            set(episode_files) != expected
                            or any(
                                file_id not in imported_ids for file_id in episode_files.values()
                            )
                            or set(episode_files.values()) != imported_ids
                        ):
                            raise ArrError(
                                "Imported episode assignments could not be confirmed; check Sonarr"
                            )
                    state["file_ids"] = [f["id"] for f in imported]
                    await self.send(
                        job_id,
                        state,
                        client,
                        {
                            "name": "RenameFiles",
                            f"{client.kind}Id": state["target_id"],
                            "files": state["file_ids"],
                        },
                        "rename",
                    )
                    deadline = loop.time() + COMMAND_POLL_TIMEOUT_SECONDS
                    continue
                outputs = [
                    f["path"]
                    for f in files
                    if f["id"] in state["file_ids"] and isinstance(f.get("path"), str) and f["path"]
                ]
                if len(outputs) != len(state["file_ids"]):
                    raise ArrError(
                        "The server finished renaming but did not confirm all final paths"
                    )
                state.update(status="complete", outputs=outputs)
                await self.record(job_id, state, f"Names processed by {client.provider.title()}")
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Transport errors during POST may mean the command was accepted: don't auto-retry.
            state["status"] = "uncertain" if state.get("phase") == "sending" else "failed"
            message = (
                str(exc)
                if isinstance(exc, ArrError)
                else "Naming handoff failed. Check the integration settings and server activity"
            )
            await self.record(job_id, state, message)
