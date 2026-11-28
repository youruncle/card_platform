"""Real PostgreSQL, isolated schema, no application/knowledge database fixtures."""
import importlib
import os
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
import pytest


@pytest.fixture
def store(tmp_path):
    url = os.environ.get('INTAKE_TEST_DATABASE_URL')
    if not url:
        pytest.skip('requires isolated INTAKE_TEST_DATABASE_URL')
    schema = 'intake_test_' + uuid4().hex
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as connection:
        connection.execute(f'CREATE SCHEMA {schema}')
        connection.execute(f'SET search_path TO {schema},public')
        migration = Path(__file__).resolve().parents[3] / 'db/migrations/0087_knowledge_intake_queue.sql'
        assert migration.is_file(), 'durable intake queue migration is missing'
        connection.execute(migration.read_text())
        queue = importlib.import_module('card_platform.knowledge_intake_queue').IntakeQueue(connection)
        target = dict(target_hash='a' * 64, identity={'player_name': 'Alpha'}, card_id='official:1')
        queue.create_batch('pilot', dict(id=str(uuid4()), version_number=23, checksum='b' * 64),
                           dict(targets=[target], selected_targets=1), tmp_path)
        try:
            yield queue, connection
        finally:
            connection.execute(f'DROP SCHEMA {schema} CASCADE')


def test_repeated_init_preserves_finished_tasks_and_rejects_changed_scope(store):
    queue, _ = store
    batch = queue.batch('pilot')
    task = queue.claim('pilot')
    assert queue.finish(task['id'], task['lease_token'], dict(status='no_results', attempts=[], candidates=[]))
    plan = dict(targets=[task['target']], selected_targets=1)
    queue.create_batch('pilot', batch['publication'], plan, batch['data_root'])
    assert queue.claim('pilot') is None
    with pytest.raises(ValueError, match='frozen'):
        queue.create_batch('pilot', {**batch['publication'], 'checksum': 'c' * 64}, plan, batch['data_root'])


def test_expired_lease_is_reclaimed_and_old_worker_cannot_finish(store):
    queue, connection = store
    first = queue.claim('pilot')
    connection.execute("UPDATE knowledge_intake_task SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                       (first['id'],))
    second = queue.claim('pilot')
    assert second['id'] == first['id'] and second['lease_token'] != first['lease_token']
    assert not queue.finish(first['id'], first['lease_token'], dict(status='no_results'))
    assert queue.finish(second['id'], second['lease_token'], dict(status='no_results', candidates=[]))


def test_active_lease_is_not_claimed_twice(store):
    queue, _ = store
    assert queue.claim('pilot') is not None
    assert queue.claim('pilot') is None


def test_blocked_source_does_not_spin_and_reports_pending_candidates(store):
    queue, _ = store
    task = queue.claim('pilot')
    assert queue.finish(task['id'], task['lease_token'], dict(status='blocked', attempts=[{'outcome': 'blocked'}]))
    assert queue.claim('pilot') is None
    report = queue.report('pilot')
    assert report['tasks'] == {'blocked': 1}
    assert report['published_images'] == 0 and report['knowledge_complete'] is False


def test_candidate_cannot_be_exported_until_reviewed(store):
    queue, _ = store
    task = queue.claim('pilot')
    result = dict(status='captured', candidates=[dict(content_sha256='d' * 64, images=[], source_url='x')])
    assert queue.finish(task['id'], task['lease_token'], result)
    assert queue.report('pilot')['candidates'] == {'pending_review': 1}
    assert queue.accepted('pilot') == []


def test_error_retry_budget_is_finite(store):
    queue, connection = store
    for _ in range(3):
        task = queue.claim('pilot', max_attempts=3)
        assert task is not None
        assert queue.finish(task['id'], task['lease_token'], dict(status='error', diagnostic='temporary'))
        connection.execute("UPDATE knowledge_intake_task SET available_at=now()-interval '1 second'")
    assert queue.claim('pilot', max_attempts=3) is None


def test_retry_keeps_prior_attempt_evidence_and_actual_request_counts(store):
    queue, connection = store
    first = queue.claim('pilot')
    queue.finish(first['id'], first['lease_token'], dict(status='error', http_requests=2,
                 attempts=[{'query': 'first', 'diagnostic': 'timeout'}]))
    connection.execute("UPDATE knowledge_intake_task SET available_at=now()-interval '1 second'")
    second = queue.claim('pilot')
    queue.finish(second['id'], second['lease_token'], dict(status='no_results', http_requests=3,
                 attempts=[{'query': 'second', 'outcome': 'no_results'}]))
    report = queue.report('pilot')
    assert report['http_requests'] == 5 and report['attempt_records'] == 2
    events = connection.execute('SELECT result FROM knowledge_intake_attempt ORDER BY created_at').fetchall()
    assert events[0]['result']['attempts'][0]['diagnostic'] == 'timeout'


def test_review_file_cannot_modify_a_candidate_from_another_batch(store, tmp_path):
    queue, _ = store
    from card_platform.knowledge_intake_sources import content_hash
    batch = queue.batch('pilot')
    task = queue.claim('pilot')
    queue.create_batch('other', batch['publication'],
                       dict(targets=[task['target']], selected_targets=1), tmp_path / 'other')
    other = queue.claim('other')
    payload = dict(source_url='https://cardhobby.com.cn/market/item/123', images=[])
    payload['content_sha256'] = content_hash(payload)
    queue.finish(other['id'], other['lease_token'], dict(status='captured', candidates=[payload]))
    candidate = queue.candidates('other')[0]
    review = dict(candidate_sha256=payload['content_sha256'], decision='rejected',
                  reviewer='auditor', reason='wrong product')
    with pytest.raises(ValueError, match='unknown_candidate'):
        queue.review('pilot', candidate['id'], review)
    assert queue.candidates('other')[0]['decision'] == 'pending_review'


@pytest.fixture
def staged_store(store):
    queue, connection = store
    migration = Path(__file__).resolve().parents[3] / 'db/migrations/0098_knowledge_intake_steps.sql'
    assert migration.is_file(), 'durable intake step migration is missing'
    connection.execute(migration.read_text())
    with psycopg.connect(os.environ['INTAKE_TEST_DATABASE_URL'], autocommit=True, row_factory=dict_row) as second:
        schema = connection.execute('SELECT current_schema() AS name').fetchone()['name']
        second.execute(f'SET search_path TO {schema},public')
        yield queue, type(queue)(second)


def step(key, *, depends_on=(), max_attempts=3):
    return dict(step_key=key, scope_key='product:optic', route='official', stage=key,
                input_sha256='a' * 64, input={'artifact': 'catalog'},
                depends_on=list(depends_on), max_attempts=max_attempts)


def successful_output(**fields):
    return dict(status='succeeded', output_sha256='b' * 64, **fields)


def test_freeze_is_idempotent_and_rolls_back_with_batch(staged_store, tmp_path):
    queue, other = staged_store
    plan = [step('discover'), step('capture', depends_on=['discover'])]
    with pytest.raises(RuntimeError, match='undo plan'):
        with queue.db.transaction():
            queue.create_batch('atomic', {'checksum': 'c' * 64}, {'targets': []}, tmp_path)
            queue.create_steps('atomic', plan)
            with pytest.raises(ValueError, match='unknown_intake_batch'):
                other.batch('atomic')
            raise RuntimeError('undo plan')
    with pytest.raises(ValueError, match='unknown_intake_batch'):
        other.batch('atomic')
    first = queue.create_steps('pilot', plan)
    job = queue.claim_step('pilot')
    assert queue.finish_step(job['id'], job['lease_token'], successful_output())
    again = other.create_steps('pilot', plan)
    assert [row['id'] for row in again] == [row['id'] for row in first]
    assert again[0]['status'] == 'succeeded'
    with pytest.raises(ValueError, match='frozen'):
        queue.create_steps('pilot', [*plan, step('verify')])


@pytest.mark.parametrize('plan', [
    [step('first', depends_on=['missing'])],
    [step('first', depends_on=['second']), step('second', depends_on=['first'])],
    [step('first'), dict(step('first'), step_key='second')],
])
def test_freeze_refuses_invalid_prerequisite_or_duplicate_scope_route_stage(staged_store, plan):
    queue, _ = staged_store
    with pytest.raises(ValueError):
        queue.create_steps('pilot', plan)
    assert queue.steps('pilot') == []


def test_task_only_becomes_eligible_after_all_dependencies_succeed(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('decode', depends_on=['discover', 'capture']),
                                 step('discover'), step('capture')])
    first = queue.claim_step('pilot')
    second = other.claim_step('pilot')
    assert [first['step_key'], second['step_key']] == ['discover', 'capture']
    assert queue.claim_step('pilot', stages=['decode']) is None
    with pytest.raises(ValueError, match='output_sha256'):
        queue.finish_step(first['id'], first['lease_token'], {'status': 'succeeded'})
    assert queue.finish_step(first['id'], first['lease_token'], successful_output(path='document.pdf'))
    assert queue.claim_step('pilot') is None
    assert other.finish_step(second['id'], second['lease_token'], successful_output(path='images.json'))
    child = queue.claim_step('pilot', stages=['decode'])
    assert child['step_key'] == 'decode'
    assert {row['result']['path'] for row in queue.step_dependencies(child['id'])} == {'document.pdf', 'images.json'}


def test_locked_candidate_is_skipped_by_other_connection(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('first'), step('second')])
    with queue.db.transaction():
        first = queue.claim_step('pilot')
        second = other.claim_step('pilot')
        assert [first['step_key'], second['step_key']] == ['first', 'second']


def test_claim_filters_by_route_and_stage(staged_store):
    queue, _ = staged_store
    queue.create_steps('pilot', [step('official'),
                                 dict(step('review'), route='public_specimen'),
                                 dict(step('collect'), route='public_specimen')])
    job = queue.claim_step('pilot', routes=('public_specimen',), stages=('collect',))
    assert job['step_key'] == 'collect'
    assert queue.claim_step('pilot', routes=('public_specimen',), stages=('collect',)) is None
    assert queue.claim_step('pilot')['step_key'] == 'official'


def test_staged_batch_freezes_targets_without_enqueuing_them_in_v1(staged_store, tmp_path):
    queue, _ = staged_store
    publication = {'checksum': 'e' * 64}
    plan = {'targets': [{'target_hash': 'c' * 64}], 'selected_targets': 1}
    queue.create_batch('steps-only', publication, plan, tmp_path, materialize_targets=False)
    queue.create_batch('steps-only', publication, plan, tmp_path, materialize_targets=False)
    assert queue.claim('steps-only') is None
    assert queue.batch('steps-only')['plan_summary']['selected_targets'] == 1
    with pytest.raises(ValueError, match='frozen'):
        queue.create_batch('steps-only', publication, plan, tmp_path)
    with pytest.raises(ValueError, match='frozen'):
        queue.create_batch('steps-only', publication, {'targets': []}, tmp_path, materialize_targets=False)


def test_lived_database_transaction_does_not_keep_expired_lease_valid(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('first')])
    job = queue.claim_step('pilot')
    with other.db.transaction():
        transaction_time = other.db.execute('SELECT now() AS time').fetchone()['time']
        stored = queue.db.execute('''UPDATE knowledge_intake_step SET lease_expires_at=clock_timestamp()
                                     WHERE id=%s RETURNING lease_expires_at''', (job['id'],)).fetchone()
        assert transaction_time < stored['lease_expires_at']
        assert not other.renew_step(job['id'], job['lease_token'])
        assert not other.finish_step(job['id'], job['lease_token'], successful_output())


def test_expired_lease_cannot_renew_or_commit_and_takeover_records_the_abandonment(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('first')])
    job = queue.claim_step('pilot', lease_seconds=10)
    assert queue.renew_step(job['id'], job['lease_token'], lease_seconds=30)
    assert queue.steps('pilot')[0]['lease_expires_at'] > job['lease_expires_at']
    queue.db.execute('''UPDATE knowledge_intake_step SET lease_expires_at=clock_timestamp()-interval '1 second'
                        WHERE id=%s''', (job['id'],))
    assert not queue.renew_step(job['id'], job['lease_token'])
    assert not queue.finish_step(job['id'], job['lease_token'], successful_output())
    next_job = other.claim_step('pilot')
    assert next_job['id'] == job['id'] and next_job['lease_token'] != job['lease_token']
    assert not queue.finish_step(job['id'], job['lease_token'], successful_output())
    assert other.finish_step(next_job['id'], next_job['lease_token'], successful_output())
    attempts = queue.step_attempts('pilot')
    assert [row['status'] for row in attempts] == ['lease_expired', 'succeeded']
    assert attempts[1]['result']['output_sha256'] == 'b' * 64


def test_finite_retry_and_explicit_idempotent_recovery_preserve_attempt_history(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('first', max_attempts=2), step('next', depends_on=['first'])])
    first = queue.claim_step('pilot')
    assert queue.finish_step(first['id'], first['lease_token'], dict(status='error', reason='temporary'))
    assert other.claim_step('pilot') is None
    queue.db.execute('''UPDATE knowledge_intake_step SET available_at=clock_timestamp()-interval '1 second'
                        WHERE id=%s''', (first['id'],))
    second = other.claim_step('pilot')
    assert other.finish_step(second['id'], second['lease_token'], dict(status='error', reason='again'))
    assert queue.steps('pilot')[0]['status'] == 'failed'
    assert queue.claim_step('pilot') is None
    recovery = dict(actor='operator', reason='source recovered', request_id='retry-first')
    assert queue.recover_step('pilot', 'first', **recovery)
    third = other.claim_step('pilot')
    assert third['attempts'] == 3 and third['generation'] == 1
    assert queue.recover_step('pilot', 'first', **recovery)
    assert queue.claim_step('pilot') is None
    with pytest.raises(ValueError, match='request_id'):
        other.recover_step('pilot', 'first', **{**recovery, 'reason': 'different'})
    assert other.finish_step(third['id'], third['lease_token'], successful_output())
    assert queue.claim_step('pilot')['step_key'] == 'next'
    audit = queue.db.execute('''SELECT actor, reason, previous_status, previous_attempts
                                FROM knowledge_intake_step_recovery''').fetchall()
    assert audit == [dict(actor='operator', reason='source recovered', previous_status='failed', previous_attempts=2)]


def test_blocked_route_idles_until_recovery(staged_store):
    queue, other = staged_store
    queue.create_steps('pilot', [step('official', max_attempts=1), step('seal', depends_on=['official'])])
    job = queue.claim_step('pilot')
    assert queue.finish_step(job['id'], job['lease_token'], dict(status='blocked', reason='source unavailable'))
    assert other.claim_step('pilot') is None
    assert queue.recover_step('pilot', 'official', actor='operator', reason='source available', request_id='unblock')
    job = other.claim_step('pilot')
    assert job['attempts'] == 2
    other.db.execute('''UPDATE knowledge_intake_step SET lease_expires_at=clock_timestamp()-interval '1 second'
                        WHERE id=%s''', (job['id'],))
    assert queue.claim_step('pilot') is None
    assert other.steps('pilot')[0]['status'] == 'failed'
