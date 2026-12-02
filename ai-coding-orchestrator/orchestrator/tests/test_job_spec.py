"""Render the dynamically-created K8S Job spec and validate it."""
import os, asyncio, json, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update({
    'WEBHOOK_SECRET': 's', 'GITHUB_TOKEN': 't', 'GHE_PROJECT_ID': 'PVT_1',
    'GHE_STATUS_FIELD_ID': 'SDF_1', 'GHE_AI_READY_OPTION_ID': 'TODO',
    'GHE_IN_PROGRESS_OPTION_ID': 'IN_PROGRESS',
    # Make _k8s_available() return True so the (mocked) create path runs
    # without a real cluster.
    'K8S_IN_CLUSTER': 'true',
})
import main
from unittest.mock import patch

created = []
class FakeBatch:
    def create_namespaced_job(self, namespace, body, **_kwargs):
        created.append(body)
        class M:
            metadata = type('MD', (), {'uid': 'fake-uid'})()
        return M()

    def list_namespaced_job(self, namespace, **_kwargs):
        # No active Jobs in the fake: idempotency check sees an empty listing.
        class L:
            items = []
        return L()

s = main.Settings.load()
payload = {
    'action': 'card_moved', 'event': 'projects_v2_item',
    'project_card': {
        'id': 'C1', 'project_v2_item_id': 'PIV_9',
        'project': {'id': 'PVT_1', 'owner': {'login': 'acme'}, 'repository': {'name': 'app'}},
        'field': {'id': 'SDF_1', 'option_id': 'TODO'},
        'content': {'type': 'ISSUE', 'number': 42, 'title': 'Bug', 'body': 'b'},
    },
}
ev = main._parse_event(payload, s)

with patch('kubernetes.config.load_incluster_config'), patch('kubernetes.client.BatchV1Api', FakeBatch):
    name = asyncio.run(main._create_k8s_job(
        ev, repo_full='acme/app', issue_number=42, issue_title='Bug',
        issue_body='b',
        comments=[{'user': {'login': 'bob'}, 'body': 'hi', 'created_at': '2024'}],
        project_item_id='PIV_9',
    ))

body = created[0]
sp = body['spec']
print('job_name=', name)
print('backoffLimit=', sp['backoffLimit'])
print('activeDeadlineSeconds=', sp['activeDeadlineSeconds'])
print('ttlSecondsAfterFinished=', sp['ttlSecondsAfterFinished'])
print('restartPolicy=', sp['template']['spec']['restartPolicy'])
print('serviceAccountName=', sp['template']['spec']['serviceAccountName'])
print('automountServiceAccountToken=', sp['template']['spec']['automountServiceAccountToken'])
print('env keys=', [e['name'] for e in sp['template']['spec']['containers'][0]['env']])
print('securityContext=', json.dumps(sp['template']['spec']['securityContext']))
print('container securityContext=', json.dumps(sp['template']['spec']['containers'][0]['securityContext']))

import yaml
yaml.safe_dump(body)  # raises if not serialisable
print('YAML_VALID=True')
print('TOTAL_KEYS=', len(body))

# Assert no duplicate env names within `env`, and that the worker's API keys
# come from envFrom (the worker secret) rather than being duplicated in `env`.
c = sp['template']['spec']['containers'][0]
env_names = [e['name'] for e in c['env']]
assert len(env_names) == len(set(env_names)), f"duplicate env names: {env_names}"
assert 'GITHUB_TOKEN' in env_names, "GITHUB_TOKEN must be injected"
assert 'OPENAI_API_KEY' not in env_names, "OPENAI_* must come from the worker secret"
from_env_keys = set()
for ef in c.get('envFrom', []):
    sr = ef.get('secretRef', {})
    if 'name' in sr:
        from_env_keys.add(sr['name'])
assert 'ai-worker-secrets' in from_env_keys, "worker secret must be mounted via envFrom"
print('NO_ENV_DUPLICATES_OK')
