#!/usr/bin/env python3
"""Delete unsent visual duplicate memes from the database and MinIO."""
import asyncio
import logging
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import av
import numpy as np
from botocore.exceptions import ClientError
from PIL import Image, ImageFilter

from clip_indexer_app.config import config
from shared.db.models import MediaType
from shared.db.repositories import ClipEmbeddingRepository, MediaRepository
from shared.db.repositories.media import MediaMetadata
from shared.db.session import AsyncDatabaseManager
from shared.logger import setup_logging
from shared.s3.client import create_s3_client
from shared.s3.repositories import ObjectRepository
from shared.search.clip import CLIP_FRAME_MAX_SIDE
from shared.search.frames import load_frames

logger = logging.getLogger(__name__)

_WORKERS = 8
# One score block is N by this many floats: about 100MB at 100k memes.
_QUERY_BATCH = 256
# Thresholds and _same_image are copied from scripts/match_channel_posts.py.
# HNSW misses exact copies inside duplicate clusters, so this search stays in memory.
_CLIP_MIN_SIMILARITY = 0.93
# shortcut: top 50 drops a copy behind closer neighbours, raise the cap if copies survive
_CLIP_MAX_CANDIDATES = 50
# shortcut: diff 48 leaves the 46-48 gap around screenshots, change it if those are deleted
_PIXEL_MAX_DIFF = 48
_DECODE_ERRORS = (
    OSError,
    ValueError,
    IndexError,
    av.FFmpegError,
    Image.DecompressionBombError,
)


@dataclass(frozen=True)
class _Meme:
    id: int
    is_sent_tg: bool = False
    posted_message_id: int | None = None
    grouped_id: int | None = None


def _expect(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def _gray(image: Image.Image, size: tuple[int, int]) -> np.ndarray:
    resized = image.convert("L").resize(size, Image.Resampling.LANCZOS)
    return np.asarray(resized.filter(ImageFilter.GaussianBlur(1)), dtype=np.float32)


def _same_image(a: Image.Image, b: Image.Image) -> bool:
    if abs(math.log(a.width * b.height / (a.height * b.width))) > 0.02:
        return False
    scale = 512 / max(a.size)
    size = (max(1, round(a.width * scale)), max(1, round(a.height * scale)))
    return float(np.abs(_gray(a, size) - _gray(b, size)).max()) <= _PIXEL_MAX_DIFF


def _same_frames(left: list[Image.Image], right: list[Image.Image]) -> bool:
    return len(left) == len(right) and all(map(_same_image, left, right, strict=True))


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    np.maximum(norms, np.float32(1e-12), out=norms)
    return matrix / norms


def _neighbors(ids: np.ndarray, scores: np.ndarray, self_id: int) -> list[int]:
    # Drop this meme before the cap, or its own score takes one of the 50 slots.
    above = np.flatnonzero((scores >= _CLIP_MIN_SIMILARITY) & (ids != self_id))
    chosen = above[np.argsort(-scores[above])[:_CLIP_MAX_CANDIDATES]]
    return [int(media_id) for media_id in ids[chosen]]


def _pairs_for(media_type: MediaType, ids: np.ndarray, matrix: np.ndarray) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    total = len(ids)
    for start in range(0, total, _QUERY_BATCH):
        stop = min(start + _QUERY_BATCH, total)
        similarity = matrix @ matrix[start:stop].T
        batch_ids = [int(media_id) for media_id in ids[start:stop]]
        for column, self_id in enumerate(batch_ids):
            for other_id in _neighbors(ids, similarity[:, column], self_id):
                pair = (other_id, self_id) if other_id < self_id else (self_id, other_id)
                pairs.add(pair)
        logger.info(f"{media_type}: scored {stop}/{total}")
    return pairs


def _frames(objects: ObjectRepository, media: MediaMetadata) -> list[Image.Image] | None:
    try:
        data = objects.get(media.file_path)
    except ClientError as exc:
        if objects.is_missing(exc):
            logger.warning(f"Meme {media.id} is missing in MinIO, pair skipped")
            return None
        raise
    try:
        # shortcut: a video with no duration is one frame, require duration if different videos match
        return load_frames(
            data,
            media.media_type,
            video_frames=config.clip_video_frames,
            max_side=CLIP_FRAME_MAX_SIDE,
        )
    except _DECODE_ERRORS as exc:
        logger.warning(f"Meme {media.id} cannot be decoded, pair skipped: {exc!r}")
        return None


def _match_group(
    objects: ObjectRepository,
    left: MediaMetadata,
    rights: list[MediaMetadata],
) -> list[tuple[int, int]]:
    # shortcut: no frame cache, the same file downloads again, add a cache if the run is too slow
    left_frames = _frames(objects, left)
    if left_frames is None:
        return []
    matched: list[tuple[int, int]] = []
    for right in rights:
        right_frames = _frames(objects, right)
        if right_frames is not None and _same_frames(left_frames, right_frames):
            matched.append((left.id, right.id))
    return matched


def _protected(meme: _Meme) -> bool:
    return meme.is_sent_tg or meme.posted_message_id is not None or meme.grouped_id is not None


def _keep_and_drop(members: list[_Meme]) -> tuple[list[_Meme], list[_Meme]]:
    protected = [meme for meme in members if _protected(meme)]
    if protected:
        return protected, [meme for meme in members if not _protected(meme)]
    ordered = sorted(members, key=lambda meme: meme.id)
    return ordered[:1], ordered[1:]


def _victim_ids(members: list[_Meme]) -> list[int]:
    return sorted(meme.id for meme in _keep_and_drop(members)[1])


# shortcut: pixel match is not transitive, A~B~C can join, require a direct match if that deletes too much
def _clusters(pairs: list[tuple[int, int]]) -> list[set[int]]:
    parent: dict[int, int] = {}

    def find(item: int) -> int:
        parent.setdefault(item, item)
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != root:
            parent[item], item = root, parent[item]
        return root

    for left, right in pairs:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root
    groups: dict[int, set[int]] = defaultdict(set)
    for item in list(parent):
        groups[find(item)].add(item)
    return [group for group in groups.values() if len(group) > 1]


def _check_neighbors() -> None:
    ids = np.array([10, 20, 30, 40])
    scores = np.array([1.0, 0.94, 0.99, 0.92])
    _expect(_neighbors(ids, scores, 10) == [30, 20], "CLIP neighbours lost their order")
    count = _CLIP_MAX_CANDIDATES + 2
    wide_ids = np.arange(count)
    wide_scores = np.array([1.0 - index * 1e-4 for index in range(count)], dtype=np.float32)
    found = _neighbors(wide_ids, wide_scores, 0)
    expected = list(range(1, _CLIP_MAX_CANDIDATES + 1))
    _expect(found == expected, f"CLIP kept itself or cut a real neighbour: {found}")


def _check_clusters() -> None:
    found = sorted(frozenset(group) for group in _clusters([(1, 2), (2, 3), (4, 5)]))
    _expect(
        found == [frozenset({1, 2, 3}), frozenset({4, 5})],
        f"duplicate groups changed: {found}",
    )
    _expect(_victim_ids([_Meme(5), _Meme(2), _Meme(9)]) == [5, 9], "unsent group did not keep the smallest id")
    sent = [_Meme(1), _Meme(2, is_sent_tg=True), _Meme(3)]
    _expect(_victim_ids(sent) == [1, 3], "sent meme did not keep the group")
    posted = [_Meme(1, posted_message_id=10), _Meme(2, posted_message_id=11), _Meme(3)]
    _expect(_victim_ids(posted) == [3], "posted link was treated as a duplicate")
    album = [_Meme(1, grouped_id=7), _Meme(2)]
    _expect(_victim_ids(album) == [2], "album frame was treated as a duplicate")
    protected = [_Meme(1, is_sent_tg=True), _Meme(2, grouped_id=4)]
    _expect(_victim_ids(protected) == [], "protected memes were marked for deletion")


def _check() -> None:
    _check_neighbors()
    _check_clusters()


def _meme(media: MediaMetadata) -> _Meme:
    return _Meme(
        id=media.id,
        is_sent_tg=media.is_sent_tg,
        posted_message_id=media.posted_message_id,
        grouped_id=media.grouped_id,
    )


def _mark(meme: _Meme) -> str:
    if meme.is_sent_tg:
        return "sent"
    if meme.posted_message_id is not None:
        return "posted"
    if meme.grouped_id is not None:
        return "album"
    return "unsent"


def _format_group(keep: list[_Meme], drop: list[_Meme]) -> str:
    kept_memes = sorted(keep, key=lambda meme: meme.id)
    dropped = sorted(drop, key=lambda meme: meme.id)
    kept = " ".join(f"#{meme.id} {_mark(meme)}" for meme in kept_memes)
    removed = " ".join(f"#{meme.id}" for meme in dropped)
    return f"keep {kept}, delete {removed}"


def _group_key(group: tuple[list[_Meme], list[_Meme]]) -> int:
    keep, drop = group
    return min(meme.id for meme in (*keep, *drop))


def _object_repository() -> ObjectRepository:
    client = create_s3_client(
        endpoint=config.minio_endpoint,
        access_key=config.minio_access_key,
        secret_key=config.minio_secret_key,
        secure=config.minio_secure,
    )
    return ObjectRepository(client=client, bucket=config.minio_bucket)


async def _load_vectors(
    embeddings: ClipEmbeddingRepository,
    media_type: MediaType,
) -> tuple[np.ndarray, np.ndarray]:
    logger.info(f"Loading {media_type} embeddings")
    ids: list[int] = []
    chunks: list[np.ndarray] = []
    async for rows in embeddings.iter_by_media_type(media_type, batch_size=5000):
        if not rows:
            continue
        ids.extend(row.media_id for row in rows)
        chunks.append(np.array([row.embedding for row in rows], dtype=np.float32))
        logger.info(f"{len(ids)} {media_type} embeddings")
    logger.info(f"{len(ids)} {media_type} embeddings loaded")
    if not chunks:
        return np.empty(0, dtype=np.int64), np.empty((0, 0), dtype=np.float32)
    return np.array(ids), _normalize(np.concatenate(chunks))


async def _confirm_pairs(
    objects: ObjectRepository,
    medias: dict[int, MediaMetadata],
    pairs: set[tuple[int, int]],
) -> list[tuple[int, int]]:
    grouped: dict[int, list[int]] = defaultdict(list)
    for left_id, right_id in pairs:
        if left_id in medias and right_id in medias:
            grouped[left_id].append(right_id)
    workers = asyncio.Semaphore(_WORKERS)
    confirmed: list[tuple[int, int]] = []
    done = 0
    total = len(grouped)
    pair_count = sum(len(right_ids) for right_ids in grouped.values())
    logger.info(f"Pixel check: {pair_count} pairs from {total} memes")

    async def compare(left_id: int, right_ids: list[int]) -> None:
        nonlocal done
        rights = [medias[right_id] for right_id in right_ids]
        async with workers:
            found = await asyncio.to_thread(_match_group, objects, medias[left_id], rights)
        confirmed.extend(found)
        done += 1
        if done == total or done % 100 == 0:
            logger.info(f"Pixel check {done}/{total} memes, {len(confirmed)} pairs match")

    await asyncio.gather(*(compare(left_id, right_ids) for left_id, right_ids in grouped.items()))
    return confirmed


async def _deletion_plan(
    medias: MediaRepository,
    clusters: list[set[int]],
) -> list[tuple[list[_Meme], list[_Meme]]]:
    # Sender may have posted one of these memes while the frames were loading.
    ids = [media_id for cluster in clusters for media_id in cluster]
    fresh = await medias.list_by_ids(ids)
    groups: list[tuple[list[_Meme], list[_Meme]]] = []
    for cluster in clusters:
        members = [_meme(fresh[media_id]) for media_id in cluster if media_id in fresh]
        if len(members) < 2:
            continue
        keep, drop = _keep_and_drop(members)
        if drop:
            groups.append((keep, drop))
    groups.sort(key=_group_key)
    return groups


def confirm_delete(count: int) -> bool:
    answer = input(
        f"Delete these {count} unsent duplicates from MinIO and the database? [y/N] "
    ).strip().lower()
    return answer in {"y", "yes"}


async def _delete_victims(
    medias: MediaRepository,
    objects: ObjectRepository,
    victims: list[_Meme],
) -> int:
    deleted = 0
    skipped = 0
    failed = 0
    total = len(victims)
    logger.info(f"Deleting {total} memes")
    for index, meme in enumerate(victims, start=1):
        file_path = await medias.delete_if_unsent(meme.id)
        if file_path is None:
            skipped += 1
            logger.info(f"{index}/{total} #{meme.id} left in place")
            continue
        try:
            await asyncio.to_thread(objects.delete, file_path)
        except Exception as exc:
            failed += 1
            logger.error(f"{index}/{total} #{meme.id} row deleted, MinIO object {file_path} kept: {exc!r}")
            continue
        deleted += 1
        logger.info(f"{index}/{total} #{meme.id} deleted ({file_path})")
    logger.info(f"Done: {deleted} deleted, {skipped} left in place, {failed} failed")
    return 1 if failed else 0


async def _candidate_pairs(
    embeddings: ClipEmbeddingRepository,
) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    for media_type in MediaType:
        ids, matrix = await _load_vectors(embeddings, media_type)
        if len(ids) < 2:
            continue
        pairs |= _pairs_for(media_type, ids, matrix)
    return pairs


async def _run(medias: MediaRepository, embeddings: ClipEmbeddingRepository) -> int:
    missing = await embeddings.count_missing()
    logger.info(f"{missing} memes have no CLIP embedding and will be skipped")
    models = await embeddings.distinct_models()
    if not models:
        logger.info("No CLIP embeddings, nothing to delete")
        return 0
    if len(models) != 1:
        logger.error(f"CLIP embeddings use {models}, refusing to cluster mixed models")
        return 1
    logger.info("Loading memes")
    loaded = await medias.list_by_where("true")
    logger.info(f"Loaded {len(loaded)} memes")
    medias_by_id = {media.id: media for media in loaded}
    pairs = await _candidate_pairs(embeddings)
    logger.info(f"{len(pairs)} CLIP candidate pairs")
    confirmed = []
    if pairs:
        confirmed = await _confirm_pairs(_object_repository(), medias_by_id, pairs)
    logger.info(f"{len(confirmed)} pairs confirmed by pixels")
    clusters = _clusters(confirmed)
    logger.info(f"{len(clusters)} duplicate groups")
    groups = await _deletion_plan(medias, clusters) if clusters else []
    victims = [meme for _, drop in groups for meme in sorted(drop, key=lambda meme: meme.id)]
    if not victims:
        logger.info("No unsent duplicates")
        return 0
    logger.info(f"{len(groups)} groups, {len(victims)} to delete")
    for keep, drop in groups:
        logger.info(_format_group(keep, drop))
    if not confirm_delete(len(victims)):
        logger.info("Aborted")
        return 0
    return await _delete_victims(medias, _object_repository(), victims)


async def main() -> int:
    db = AsyncDatabaseManager(config.database_url)
    medias = MediaRepository(db)
    embeddings = ClipEmbeddingRepository(db)
    try:
        return await _run(medias, embeddings)
    finally:
        await db.dispose()


if __name__ == "__main__":
    setup_logging(logging.INFO)
    _check()
    sys.exit(asyncio.run(main()))
