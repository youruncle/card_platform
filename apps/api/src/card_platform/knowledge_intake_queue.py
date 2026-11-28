"""PostgreSQL task ledger, separate from published knowledge and user holdings."""
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
import re
from uuid import uuid4

from psycopg.types.json import Jsonb

from card_platform.knowledge_intake_sources import content_hash


_STEP_IDENTITY_FIELDS = ('scope_key', 'route', 'stage', 'input_sha256')
_SHA256 = re.compile(r'[a-f0-9]{64}')


def _step_plan(steps):
    plan, graph, identities = [], {}, set()
    for step in steps:
        fields = ('step_key', *_STEP_IDENTITY_FIELDS)
        if not all(isinstance(step.get(field), str) and step[field].strip() for field in fields):
            raise ValueError('invalid_intake_step_identity')
        if not _SHA256.fullmatch(step['input_sha256']):
            raise ValueError('invalid_step_input_sha256')
        identity = tuple(step[field] for field in _STEP_IDENTITY_FIELDS)
        key = step['step_key']
        if key in graph or identity in identities:
            raise ValueError('duplicate_intake_step')
        payload, maximum = step.get('input', {}), step.get('max_attempts', 3)
        if not isinstance(payload, dict) or type(maximum) is not int or not 1 <= maximum <= 10:
            raise ValueError('invalid_step_input_or_retry_limit')
        dependencies = step.get('depends_on', [])
        if (not isinstance(dependencies, (list, tuple))
                or any(not isinstance(dep, str) for dep in dependencies)
                or len(dependencies) != len(set(dependencies))):
            raise ValueError('invalid_step_dependencies')
        graph[key] = sorted(dependencies)
        identities.add(identity)
        plan.append({**{field: step[field] for field in fields}, 'input': payload,
                     'depends_on': graph[key], 'max_attempts': maximum})
    if any(dep not in graph for deps in graph.values() for dep in deps):
        raise ValueError('unknown_step_dependency')
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError('cyclic_step_dependencies') from exc
    return plan


def _check_step_lease_seconds(lease_seconds):
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 7200:
        raise ValueError('invalid_step_lease_seconds')


class IntakeQueue:
    def __init__(self, connection):
        self.db = connection

    def batch(self, batch_id):
        row = self.db.execute('SELECT * FROM knowledge_intake_batch WHERE batch_id=%s',
                              (batch_id,)).fetchone()
        if not row:
            raise ValueError('unknown_intake_batch')
        return row

    def create_batch(self, batch_id, publication, plan, data_root, *, materialize_targets=True):
        digest = content_hash(plan if materialize_targets else {'plan': plan, 'materialize_targets': False})
        root = str(Path(data_root).resolve())
        summary = {k: v for k, v in plan.items() if k != 'targets'}
        with self.db.transaction():
            self.db.execute('''INSERT INTO knowledge_intake_batch
                (batch_id,publication,plan_summary,plan_sha256,data_root) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT (batch_id) DO NOTHING''',
                (batch_id, Jsonb(publication), Jsonb(summary), digest, root))
            current = self.batch(batch_id)
            if (current['publication'] != publication or current['plan_sha256'] != digest
                    or current['data_root'] != root):
                raise ValueError('frozen_batch_scope_or_cloud_baseline_changed')
            if materialize_targets:
                for priority, target in enumerate(plan['targets']):
                    self.db.execute('''INSERT INTO knowledge_intake_task
                        (batch_id,target_hash,target,priority) VALUES (%s,%s,%s,%s)
                        ON CONFLICT (batch_id,target_hash) DO NOTHING''',
                        (batch_id, target['target_hash'], Jsonb(target), priority))
        return current

    def _lock_step_batch(self, batch_id):
        row = self.db.execute('''SELECT step_plan_sha256 FROM knowledge_intake_batch
            WHERE batch_id=%s FOR UPDATE''', (batch_id,)).fetchone()
        if not row:
            raise ValueError('unknown_intake_batch')
        return row

    def create_steps(self, batch_id, steps):
        """Freeze an ordered, immutable graph without resetting existing step progress."""
        plan = _step_plan(steps)
        digest = content_hash(plan)
        with self.db.transaction():
            frozen_digest = self._lock_step_batch(batch_id)['step_plan_sha256']
            if frozen_digest is not None and frozen_digest != digest:
                raise ValueError('frozen_intake_step_plan_changed')
            if frozen_digest is None:
                with self.db.cursor() as cursor:
                    cursor.executemany('''INSERT INTO knowledge_intake_step
                        (batch_id,step_key,scope_key,route,stage,input_sha256,input,priority,max_attempts)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)''', [
                        (batch_id, step['step_key'], *(step[field] for field in _STEP_IDENTITY_FIELDS),
                         Jsonb(step['input']), priority, step['max_attempts'])
                        for priority, step in enumerate(plan)
                    ])
                    cursor.executemany('''INSERT INTO knowledge_intake_step_dependency
                        (batch_id,step_key,prerequisite_key) VALUES (%s,%s,%s)''', [
                        (batch_id, step['step_key'], dependency)
                        for step in plan for dependency in step['depends_on']
                    ])
                self.db.execute('''UPDATE knowledge_intake_batch SET step_plan_sha256=%s
                    WHERE batch_id=%s''', (digest, batch_id))
            return self.steps(batch_id)

    def steps(self, batch_id):
        self.batch(batch_id)
        return self.db.execute('''SELECT * FROM knowledge_intake_step
            WHERE batch_id=%s ORDER BY priority''', (batch_id,)).fetchall()

    def step_dependencies(self, step_id):
        return self.db.execute('''SELECT prerequisite.* FROM knowledge_intake_step step
            JOIN knowledge_intake_step_dependency dep USING (batch_id,step_key)
            JOIN knowledge_intake_step prerequisite ON prerequisite.batch_id=dep.batch_id
                AND prerequisite.step_key=dep.prerequisite_key
            WHERE step.id=%s ORDER BY prerequisite.priority''', (step_id,)).fetchall()

    def step_attempts(self, batch_id):
        self.batch(batch_id)
        return self.db.execute('''SELECT attempt.*,step.step_key,step.stage,step.route
            FROM knowledge_intake_step_attempt attempt JOIN knowledge_intake_step step
                ON step.id=attempt.step_id WHERE step.batch_id=%s
            ORDER BY step.priority,attempt.attempt_number''', (batch_id,)).fetchall()

    def _reap_steps(self, batch_id, stages, routes):
        self.db.execute('''WITH expired AS (
                SELECT id FROM knowledge_intake_step
                WHERE batch_id=%s AND status='running' AND lease_expires_at<=clock_timestamp()
                  AND (%s::text[] IS NULL OR stage=ANY(%s))
                  AND (%s::text[] IS NULL OR route=ANY(%s))
                FOR UPDATE SKIP LOCKED
            ), reclaimed AS (
                UPDATE knowledge_intake_step step SET
                    status=CASE WHEN step.attempts-step.generation_start_attempt>=step.max_attempts
                        THEN 'failed' ELSE 'queued' END,
                    lease_token=NULL,lease_expires_at=NULL,available_at=clock_timestamp(),
                    updated_at=clock_timestamp(),result='{"status":"lease_expired"}'::jsonb
                FROM expired WHERE step.id=expired.id RETURNING step.id,step.attempts,step.result
            ) UPDATE knowledge_intake_step_attempt attempt SET
                status='lease_expired',finished_at=clock_timestamp(),result=reclaimed.result
            FROM reclaimed WHERE attempt.step_id=reclaimed.id AND attempt.attempt_number=reclaimed.attempts''',
            (batch_id, stages, stages, routes, routes))

    def claim_step(self, batch_id, *, lease_seconds=300, stages=None, routes=None):
        _check_step_lease_seconds(lease_seconds)
        stages = list(stages) if stages is not None else None
        routes = list(routes) if routes is not None else None
        with self.db.transaction():
            self.batch(batch_id)
            self._reap_steps(batch_id, stages, routes)
            step = self.db.execute('''WITH selected AS (
                SELECT candidate.id FROM knowledge_intake_step candidate
                WHERE candidate.batch_id=%s AND candidate.status IN ('queued','retry_wait')
                    AND candidate.available_at<=clock_timestamp()
                    AND candidate.attempts-candidate.generation_start_attempt<candidate.max_attempts
                    AND (%s::text[] IS NULL OR candidate.stage=ANY(%s))
                    AND (%s::text[] IS NULL OR candidate.route=ANY(%s))
                    AND NOT EXISTS (
                        SELECT 1 FROM knowledge_intake_step_dependency dep
                        JOIN knowledge_intake_step prerequisite ON prerequisite.batch_id=dep.batch_id
                            AND prerequisite.step_key=dep.prerequisite_key
                        WHERE dep.batch_id=candidate.batch_id AND dep.step_key=candidate.step_key
                            AND prerequisite.status<>'succeeded'
                    )
                ORDER BY candidate.priority FOR UPDATE OF candidate SKIP LOCKED LIMIT 1
            ) UPDATE knowledge_intake_step step SET status='running',attempts=step.attempts+1,
                lease_token=%s,lease_expires_at=clock_timestamp()+make_interval(secs=>%s),
                updated_at=clock_timestamp() FROM selected WHERE step.id=selected.id RETURNING step.*''',
                (batch_id, stages, stages, routes, routes, uuid4(), lease_seconds)).fetchone()
            if step:
                self.db.execute('''INSERT INTO knowledge_intake_step_attempt
                    (step_id,attempt_number,generation,lease_token) VALUES (%s,%s,%s,%s)''',
                    (step['id'], step['attempts'], step['generation'], step['lease_token']))
            return step

    def _lock_step_lease(self, step_id, lease_token):
        # Check time in the subsequent statement, after any wait for this row lock.
        return self.db.execute('''SELECT id FROM knowledge_intake_step
            WHERE id=%s AND status='running' AND lease_token=%s FOR UPDATE''',
            (step_id, lease_token)).fetchone()

    def renew_step(self, step_id, lease_token, *, lease_seconds=300):
        _check_step_lease_seconds(lease_seconds)
        with self.db.transaction():
            if not self._lock_step_lease(step_id, lease_token):
                return False
            renewed = self.db.execute('''UPDATE knowledge_intake_step SET
                lease_expires_at=greatest(lease_expires_at,clock_timestamp()+make_interval(secs=>%s)),
                updated_at=clock_timestamp() WHERE id=%s AND lease_expires_at>clock_timestamp()''',
                (lease_seconds, step_id))
            return renewed.rowcount == 1

    def finish_step(self, step_id, lease_token, result):
        status = result.get('status')
        if status not in {'succeeded', 'blocked', 'error'}:
            raise ValueError('invalid_step_completion_status')
        output = result.get('output_sha256') if status == 'succeeded' else None
        if status == 'succeeded' and (not isinstance(output, str) or not _SHA256.fullmatch(output)):
            raise ValueError('successful_step_requires_output_sha256')
        with self.db.transaction():
            if not self._lock_step_lease(step_id, lease_token):
                return False
            row = self.db.execute('''UPDATE knowledge_intake_step SET status=CASE
                    WHEN %s<>'error' THEN %s
                    WHEN attempts-generation_start_attempt>=max_attempts THEN 'failed' ELSE 'retry_wait' END,
                output_sha256=%s,result=%s,lease_token=NULL,lease_expires_at=NULL,
                available_at=clock_timestamp()+make_interval(secs=>60*power(2,attempts-generation_start_attempt)::int),
                updated_at=clock_timestamp() WHERE id=%s AND lease_expires_at>clock_timestamp()
                RETURNING attempts''', (status, status, output, Jsonb(result), step_id)).fetchone()
            if not row:
                return False
            attempt = self.db.execute('''UPDATE knowledge_intake_step_attempt SET status=%s,
                result=%s,finished_at=clock_timestamp() WHERE step_id=%s AND attempt_number=%s
                AND lease_token=%s AND status='running' ''',
                (status, Jsonb(result), step_id, row['attempts'], lease_token))
            if attempt.rowcount != 1:
                raise RuntimeError('missing_active_step_attempt')
            return True

    def recover_step(self, batch_id, step_key, *, actor, reason, request_id):
        """Reopen a failed or blocked step with a new, finite retry generation."""
        if not all(isinstance(value, str) and value.strip() for value in (actor, reason, request_id)):
            raise ValueError('step_recovery_requires_actor_reason_and_request_id')
        with self.db.transaction():
            self._lock_step_batch(batch_id)
            existing = self.db.execute('''SELECT step_key,actor,reason FROM knowledge_intake_step_recovery
                WHERE batch_id=%s AND request_id=%s''', (batch_id, request_id)).fetchone()
            if existing:
                if existing != dict(step_key=step_key, actor=actor, reason=reason):
                    raise ValueError('step_recovery_request_id_conflict')
                return True
            step = self.db.execute('''SELECT id,status,attempts,generation FROM knowledge_intake_step
                WHERE batch_id=%s AND step_key=%s FOR UPDATE''', (batch_id, step_key)).fetchone()
            if not step:
                raise ValueError('unknown_intake_step')
            if step['status'] not in {'failed', 'blocked'}:
                return False
            self.db.execute('''INSERT INTO knowledge_intake_step_recovery
                (batch_id,request_id,step_key,actor,reason,previous_status,previous_attempts,generation)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
                (batch_id, request_id, step_key, actor, reason, step['status'], step['attempts'], step['generation'] + 1))
            self.db.execute('''UPDATE knowledge_intake_step SET status='queued',generation=generation+1,
                generation_start_attempt=attempts,result=NULL,available_at=clock_timestamp(),
                updated_at=clock_timestamp() WHERE id=%s''', (step['id'],))
            return True

    def claim(self, batch_id, *, max_attempts=3, lease_seconds=3600):
        if not 1 <= max_attempts <= 10 or not 1 <= lease_seconds <= 7200:
            raise ValueError('invalid_queue_limits')
        self.batch(batch_id)
        self.db.execute('''UPDATE knowledge_intake_task SET status='error',lease_token=NULL,
            lease_expires_at=NULL,updated_at=now() WHERE batch_id=%s AND status='running'
            AND lease_expires_at<now() AND attempts >= %s''', (batch_id, max_attempts))
        return self.db.execute('''WITH selected AS (
            SELECT id FROM knowledge_intake_task WHERE batch_id=%s AND attempts<%s
            AND (status='queued' OR (status='error' AND available_at<=now())
                 OR (status='running' AND lease_expires_at<now()))
            ORDER BY priority FOR UPDATE SKIP LOCKED LIMIT 1)
            UPDATE knowledge_intake_task t SET status='running',attempts=t.attempts+1,
                lease_token=%s,lease_expires_at=now()+make_interval(secs=>%s),updated_at=now()
            FROM selected WHERE t.id=selected.id RETURNING t.*''',
            (batch_id, max_attempts, uuid4(), lease_seconds)).fetchone()

    def finish(self, task_id, lease_token, result):
        status = result.get('status')
        if status not in {'captured', 'no_results', 'blocked', 'error'}:
            raise ValueError('invalid_task_completion_status')
        with self.db.transaction():
            row = self.db.execute('''UPDATE knowledge_intake_task SET status=%s,result=%s,
                lease_token=NULL,lease_expires_at=NULL,
                available_at=now()+make_interval(secs=>60*power(2,attempts)::int),updated_at=now()
                WHERE id=%s AND status='running' AND lease_token=%s AND lease_expires_at>now()
                RETURNING id,attempts''', (status, Jsonb(result), task_id, lease_token)).fetchone()
            if not row:
                return False
            self.db.execute('''INSERT INTO knowledge_intake_attempt
                (task_id,attempt_number,result) VALUES (%s,%s,%s)''',
                (task_id, row['attempts'], Jsonb(result)))
            for candidate in result.get('candidates', []):
                self.db.execute('''INSERT INTO knowledge_intake_candidate
                    (task_id,content_sha256,payload) VALUES (%s,%s,%s)
                    ON CONFLICT (task_id,content_sha256) DO NOTHING''',
                    (task_id, candidate['content_sha256'], Jsonb(candidate)))
        return True

    def candidates(self, batch_id, *, decision=None):
        self.batch(batch_id)
        return self.db.execute('''SELECT c.*,t.target FROM knowledge_intake_candidate c
            JOIN knowledge_intake_task t ON t.id=c.task_id
            WHERE t.batch_id=%s AND (%s::text IS NULL OR c.decision=%s)
            ORDER BY t.priority,c.created_at,c.id''', (batch_id, decision, decision)).fetchall()

    def accepted(self, batch_id):
        return self.candidates(batch_id, decision='accepted')

    def review(self, batch_id, candidate_id, review):
        from card_platform.knowledge_intake_worker import validate_review
        with self.db.transaction():
            candidate = self.db.execute('''SELECT c.*,t.target,b.data_root FROM
                knowledge_intake_candidate c JOIN knowledge_intake_task t ON t.id=c.task_id
                JOIN knowledge_intake_batch b ON b.batch_id=t.batch_id
                WHERE c.id=%s AND t.batch_id=%s FOR UPDATE OF c''',
                (candidate_id, batch_id)).fetchone()
            if not candidate:
                raise ValueError('unknown_candidate')
            validate_review(candidate, review, Path(candidate['data_root']))
            self.db.execute('''INSERT INTO knowledge_intake_review_event
                (candidate_id,content_sha256,review) VALUES (%s,%s,%s)''',
                (candidate_id, candidate['content_sha256'], Jsonb(review)))
            self.db.execute('''UPDATE knowledge_intake_candidate SET decision=%s,review=%s,
                reviewed_at=now() WHERE id=%s''',
                (review['decision'], Jsonb(review), candidate_id))

    def report(self, batch_id):
        batch = self.batch(batch_id)
        tasks = {r['status']: r['n'] for r in self.db.execute('''SELECT status,count(*) n
            FROM knowledge_intake_task WHERE batch_id=%s GROUP BY status''', (batch_id,))}
        candidates = {r['decision']: r['n'] for r in self.db.execute('''SELECT decision,count(*) n
            FROM knowledge_intake_candidate c JOIN knowledge_intake_task t ON t.id=c.task_id
            WHERE t.batch_id=%s GROUP BY decision''', (batch_id,))}
        totals = self.db.execute('''SELECT count(DISTINCT image->>'sha256') AS images
            FROM knowledge_intake_candidate c JOIN knowledge_intake_task t ON t.id=c.task_id
            CROSS JOIN LATERAL jsonb_array_elements(c.payload->'images') image
            WHERE t.batch_id=%s''', (batch_id,)).fetchone()
        attempts = self.db.execute('''SELECT count(*) AS n,
            coalesce(sum((a.result->>'http_requests')::int),0) AS requests
            FROM knowledge_intake_attempt a JOIN knowledge_intake_task t ON t.id=a.task_id
            WHERE t.batch_id=%s''', (batch_id,)).fetchone()
        return dict(batch_id=batch_id, publication=batch['publication'],
                    plan=batch['plan_summary'], tasks=tasks, candidates=candidates,
                    captured_unique_images=totals['images'],
                    attempt_records=attempts['n'], http_requests=attempts['requests'],
                    accepted_candidates_unpublished=candidates.get('accepted', 0),
                    published_images=0, knowledge_complete=False,
                    meaning='acquisition/review ledger; cloud knowledge release is separate')
