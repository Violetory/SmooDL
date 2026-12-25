import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from smoodl.config import Settings
from smoodl.domain import DownloadStrategy, Job, MediaAsset, MediaKind, MediaVariant
from smoodl.services.materializer import DefaultMaterializer
from smoodl.storage.local import LocalArtifactStorage


@pytest.mark.asyncio
async def test_materialization_downloads_inspected_asset_without_reextracting(
    tmp_path, monkeypatch
):
    monkeypatch.setattr('smoodl.services.materializer.shutil.which', lambda _: '/usr/bin/tool')
    info = {'id': 'selected-video', 'title': 'selected', 'url': 'https://cdn.example/video.mp4'}
    observed = []

    async def run(executable, *args, **kwargs):
        assert executable == 'yt-dlp'
        assert '--load-info-json' in args
        info_path = Path(args[args.index('--load-info-json') + 1])
        assert json.loads(info_path.read_text()) == info
        assert info_path.stat().st_mode & 0o777 == 0o600
        assert 'https://example.com/post' not in args
        observed.append(info_path)
        (info_path.parent / 'selected.mp4').write_bytes(b'test media')

    settings = Settings(data_dir=tmp_path)
    materializer = DefaultMaterializer(settings, AsyncMock(run=run), LocalArtifactStorage(tmp_path))
    materializer._store_artifact = AsyncMock(return_value='saved')
    job = Job(source_url='https://example.com/post')
    asset = MediaAsset(index=1, kind=MediaKind.VIDEO)
    variant = MediaVariant(
        url=job.source_url,
        strategy=DownloadStrategy.YT_DLP,
        tool_metadata={'info_json': info},
    )
    assert await materializer.materialize(job, asset, variant) == 'saved'
    assert not observed[0].exists()
    assert materializer._store_artifact.call_args.kwargs['filename'] == 'selected.mp4'
