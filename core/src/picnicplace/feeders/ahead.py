"""Feeders told to advance before the pick that needs it: the next part is in the pick
pocket, not yet picked.

Kept by feeder ID (the part goes with its feeder to another slot), and on disk as
``fed-ahead.json``, so a pause, a stop, or a restart of the core does not feed past a good
part."""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from picnicplace.feeders.photon import FeedUnderWay
from picnicplace.machine.errors import FeedNotAnsweredError
from picnicplace.storage import write_atomic

log = logging.getLogger(__name__)


@dataclass
class FedAhead:
    """One feeder's part waiting in its pick pocket."""

    under_way: FeedUnderWay | None = None
    """Its feed, if the feeder has not yet been asked whether it is done."""
    unanswered: FeedNotAnsweredError | None = None
    """The feeder did not answer its feed: the tape may or may not have moved."""
    kept: bool = False
    """Fed before the run was last started or resumed. The feeder may have been handled
    since, and the part lost from its pocket."""


class FedAheadStore:
    """Which feeders have a part waiting, by feeder ID."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._feeders: dict[str, FedAhead] = {uuid: FedAhead(kept=True) for uuid in self._load()}

    def _load(self) -> list[str]:
        if self._path is None or not self._path.is_file():
            return []
        try:
            data: object = json.loads(self._path.read_text())
        except (OSError, ValueError) as e:
            # Only a part from each feeder is at stake: each is fed past it.
            log.warning("could not read %s: %s", self._path, e)
            return []
        if not isinstance(data, list):
            return []
        return [u for u in cast(list[object], data) if isinstance(u, str)]

    def _save(self) -> None:
        if self._path is not None:
            write_atomic(self._path, json.dumps(sorted(self._feeders)))

    def get(self, uuid: str | None) -> FedAhead | None:
        return self._feeders.get(uuid) if uuid is not None else None

    def add(self, uuid: str, ahead: FedAhead) -> None:
        self._feeders[uuid] = ahead
        self._save()

    def remove(self, uuid: str | None) -> FedAhead | None:
        ahead = self._feeders.pop(uuid, None) if uuid is not None else None
        if ahead is not None:
            self._save()
        return ahead

    def all(self) -> list[FedAhead]:
        return list(self._feeders.values())
