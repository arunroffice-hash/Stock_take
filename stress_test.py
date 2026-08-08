import concurrent.futures
import random
import time
import requests

BASE = 'http://127.0.0.1:8080'
NUM_USERS = 30
SUBMISSIONS_PER_USER = 40

sessions = []

for uid in range(1, NUM_USERS + 1):
    s = requests.Session()
    username = f'user{uid}'
    resp = s.post(f'{BASE}/login', data={'username': username, 'password': username}, allow_redirects=False, timeout=10)
    if resp.status_code != 302:
        raise SystemExit(f'Login failed for {username}: {resp.status_code} {resp.text[:200]}')
    sessions.append((username, s))

results = []
start_time = time.time()


def do_user_work(user_session):
    name, sess = user_session
    successes = 0
    failures = 0
    latencies = []
    for i in range(SUBMISSIONS_PER_USER):
        payload = {
            'bin_location': f'B{name}_{i:03d}',
            'item_number': f'ITEM{name}_{i:03d}',
            'item_qty': str(random.randint(1, 99)),
            'year': '2024A'
        }
        t0 = time.time()
        try:
            r = sess.post(f'{BASE}/submit', json=payload, timeout=10)
            latency = time.time() - t0
            latencies.append(latency)
            if r.status_code == 200 and r.json().get('success'):
                successes += 1
            else:
                failures += 1
                print(f'FAIL {name} iter={i} status={r.status_code} body={r.text[:200]}')
        except Exception as exc:
            failures += 1
            print(f'ERROR {name} iter={i} exc={exc}')
    return name, successes, failures, latencies

with concurrent.futures.ThreadPoolExecutor(max_workers=NUM_USERS) as executor:
    futures = [executor.submit(do_user_work, user_session) for user_session in sessions]
    for future in concurrent.futures.as_completed(futures):
        results.append(future.result())

end_time = time.time()
all_success = sum(r[1] for r in results)
all_fail = sum(r[2] for r in results)
all_latencies = [lat for r in results for lat in r[3]]
print(f'Users: {NUM_USERS}, submissions/user: {SUBMISSIONS_PER_USER}')
print(f'Total success: {all_success}, total failures: {all_fail}')
print(f'Total duration: {end_time - start_time:.2f}s')
if all_latencies:
    print(f'Avg latency: {sum(all_latencies)/len(all_latencies):.4f}s')
    print(f'Max latency: {max(all_latencies):.4f}s')
