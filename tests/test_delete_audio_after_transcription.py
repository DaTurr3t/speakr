"""DELETE_AUDIO_AFTER_TRANSCRIPTION: the media file goes once the
transcription job has ended.

With the setting on, the job queue deletes the recording's audio after a
transcription job completes, and after the last failed attempt. A retry still
finds the file, other job types leave it alone, and with the setting off
nothing changes. The transcript is kept.

SHARED-DB: every assertion is scoped to the rows the test created.
"""

import os
import sys
import uuid
from datetime import datetime
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app import app, db
from src.models import ProcessingJob, Recording, SystemSetting, User
from src.services.job_queue import FairJobQueue, job_queue

app.config['TESTING'] = True

TRANSCRIPT = "Speaker 1: The budget for next year is approved."
NOTICES = ('_emit_failure_webhook', '_emit_failure_email', '_emit_completion_webhook',
           '_emit_completion_email', '_emit_started_webhook')


@pytest.fixture(autouse=True)
def _queue_app():
    job_queue.init_app(app)
    with app.app_context():
        # Jobs other test files left waiting would be claimed first.
        ProcessingJob.query.filter(ProcessingJob.status == 'queued').update(
            {'status': 'completed', 'completed_at': datetime(2020, 1, 1)}, synchronize_session=False)
        db.session.commit()
        yield
        db.session.rollback()


@pytest.fixture(autouse=True)
def _quiet():
    patches = [patch.object(job_queue, name) for name in NOTICES]
    for p in patches:
        p.start()
    with patch('src.services.webhook_dispatch.emit_webhook_event'):
        yield
    for p in patches:
        p.stop()


@pytest.fixture
def setting(monkeypatch):
    """Sets DELETE_AUDIO_AFTER_TRANSCRIPTION in .env, with no saved value."""
    row = SystemSetting.query.filter_by(key='delete_audio_after_transcription').first()
    saved = (row.value, row.setting_type) if row else None
    if row:
        SystemSetting.set_setting('delete_audio_after_transcription', None, None, 'boolean')

    def apply(on):
        monkeypatch.setenv('DELETE_AUDIO_AFTER_TRANSCRIPTION', 'true' if on else 'false')
    yield apply
    if saved:
        SystemSetting.set_setting('delete_audio_after_transcription', saved[0], None, saved[1])


def _recording(status='QUEUED', **fields):
    suffix = uuid.uuid4().hex[:10]
    user = User(username=f"dat_{suffix}", email=f"dat_{suffix}@local.test", password='x')
    db.session.add(user)
    db.session.commit()
    name = f"dat_{suffix}.wav"
    path = os.path.join(app.config['UPLOAD_FOLDER'], name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(b'RIFF0000WAVE')
    recording = Recording(user_id=user.id, original_filename='m.wav', title='Budget',
                          audio_path=f'local://{name}', status=status, **fields)
    db.session.add(recording)
    db.session.commit()
    return recording, path


def _job(recording, job_type='transcribe', **fields):
    job = ProcessingJob(user_id=recording.user_id, recording_id=recording.id, job_type=job_type,
                        status='queued', **fields)
    db.session.add(job)
    db.session.commit()
    return job.id


def _run(job_id, job_types, queue='transcription', **runner):
    claimed = None
    for _ in range(50):
        claimed = job_queue._claim_next_job(job_types, queue)
        if claimed is None or claimed.id == job_id:
            break
    assert claimed is not None and claimed.id == job_id
    (name, effect), = runner.items()
    with patch.object(FairJobQueue, name, side_effect=effect):
        job_queue._process_job(claimed)


def _fresh(model, row_id):
    db.session.expire_all()
    return db.session.get(model, row_id)


def _transcribed(job_row, rec, params, job_type=None):
    rec.transcription = TRANSCRIPT
    rec.status = 'COMPLETED'
    db.session.commit()


@pytest.mark.parametrize('job_type', ['transcribe', 'reprocess_transcription'])
def test_the_audio_goes_once_the_transcription_completes(setting, job_type):
    setting(True)
    recording, path = _recording()
    _run(_job(recording, job_type), [job_type], _run_audio_job=_transcribed)

    recording = _fresh(Recording, recording.id)
    assert not os.path.exists(path)
    assert recording.audio_deleted_at is not None
    assert recording.transcription == TRANSCRIPT       # the transcript is kept
    assert recording.status == 'COMPLETED'


def test_with_the_setting_off_the_audio_stays(setting):
    setting(False)
    recording, path = _recording()
    _run(_job(recording), ['transcribe'], _run_audio_job=_transcribed)

    assert os.path.exists(path)
    assert _fresh(Recording, recording.id).audio_deleted_at is None
    os.remove(path)


def test_a_saved_system_setting_wins_over_env(setting):
    setting(False)
    SystemSetting.set_setting('delete_audio_after_transcription', 'true', None, 'boolean')
    recording, path = _recording()
    _run(_job(recording), ['transcribe'], _run_audio_job=_transcribed)

    assert not os.path.exists(path)


def test_a_failure_that_is_retried_keeps_the_audio(setting):
    setting(True)
    recording, path = _recording()
    job_id = _job(recording)
    _run(job_id, ['transcribe'], _run_audio_job=RuntimeError('the service is down'))

    assert _fresh(ProcessingJob, job_id).status == 'queued'   # a retry follows
    assert os.path.exists(path)
    assert _fresh(Recording, recording.id).audio_deleted_at is None
    os.remove(path)


def test_the_last_failed_attempt_deletes_the_audio(setting):
    setting(True)
    recording, path = _recording()

    class Permanent(Exception):
        permanent = True

    job_id = _job(recording)
    _run(job_id, ['transcribe'], _run_audio_job=Permanent('audio_too_long'))

    assert _fresh(ProcessingJob, job_id).status == 'failed'
    recording = _fresh(Recording, recording.id)
    assert recording.status == 'FAILED'
    assert not os.path.exists(path)
    assert recording.audio_deleted_at is not None


def test_a_summary_job_leaves_the_audio_alone(setting):
    setting(True)
    recording, path = _recording(status='SUMMARIZING', transcription=TRANSCRIPT)

    def summarized(job_row, rec, params, job_type=None):
        rec.summary = 'Budget approved.'
        rec.status = 'COMPLETED'
        db.session.commit()

    _run(_job(recording, 'summarize'), ['summarize'], queue='summary', _run_summarization=summarized)

    assert os.path.exists(path)
    assert _fresh(Recording, recording.id).audio_deleted_at is None
    os.remove(path)
