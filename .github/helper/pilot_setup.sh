#!/usr/bin/env bash
# Set up a Pilot bench for the server tests and time each phase.
# Inputs (env): FRAPPE_SRC, PILOT_SHA, PILOT_HOME, DB_ROOT_PASSWORD, WORKERS, RUNNER_TEMP,
# BENCH_HIT and SITE_HIT ("true" when the bench or site snapshot came from the cache),
# SITE_SNAPSHOT (folder that holds the site snapshot).
set -euo pipefail

BENCH="$PILOT_HOME/benches/ci"
TIMINGS="$RUNNER_TEMP/timings.tsv"

timed() {
	local name=$1
	shift
	local start end status=0
	start=$(date +%s%N)
	echo "::group::$name"
	# A subshell outside `||`, so `set -e` still stops the phase at its first failure
	set +e
	("$@")
	status=$?
	set -e
	echo "::endgroup::"
	end=$(date +%s%N)
	printf '%s\t%d\n' "$name" $(((end - start) / 1000000)) >> "$TIMINGS"
	return $status
}

# Over TCP: while the image initialises it runs a temporary server on the socket only.
sql() {
	docker exec -i mariadb mariadb --protocol=TCP -h 127.0.0.1 -u root -p"$DB_ROOT_PASSWORD" "$@"
}

install_system_packages() {
	local missing=()
	for package in libmariadb-dev mariadb-client redis-server python3-dev pkg-config libcups2-dev; do
		dpkg -s "$package" > /dev/null 2>&1 || missing+=("$package")
	done
	[ ${#missing[@]} -eq 0 ] && return 0
	echo "Installing: ${missing[*]}"
	sudo apt-get install -y -qq --no-install-recommends "${missing[@]}" || {
		sudo apt-get update -qq
		sudo apt-get install -y -qq --no-install-recommends "${missing[@]}"
	}
}

install_pilot() {
	git init -q "$PILOT_HOME"
	git -C "$PILOT_HOME" fetch -q --depth 1 https://github.com/frappe/pilot "$PILOT_SHA"
	git -C "$PILOT_HOME" checkout -q FETCH_HEAD
}

write_bench_config() {
	git -C "$FRAPPE_SRC" checkout -q -B ci-head
	mkdir -p "$BENCH"
	cat > "$PILOT_HOME/benches/common_config.toml" <<-EOF
		country = "India"

		[mariadb]
		host = "127.0.0.1"
		port = 3306
		admin_user = "root"
		root_password = "$DB_ROOT_PASSWORD"
		existing = true
	EOF
	cat > "$BENCH/bench.toml" <<-EOF
		[bench]
		name = "ci"
		python = "3.14"
		http_port = 8000
		socketio_port = 9000
		watch_apps_js = false
		reload_python = false

		[[apps]]
		name = "frappe"
		repo = "$FRAPPE_SRC"
		branch = "ci-head"

		[redis]
		cache_port = 13000
		queue_port = 11000

		[[workers]]
		queues = ["default", "short", "long"]
		count = 1
	EOF
}

# mariadb-admin ping succeeds even when the login is refused, so log in for real.
wait_for_database() {
	local deadline=$((SECONDS + 90))
	until sql -e "SELECT 1" > /dev/null 2>&1; do
		[ $SECONDS -lt $deadline ] || return 1
		sleep 0.5
	done
}

install_test_requirements() {
	uv pip install --quiet --python "$BENCH/env/bin/python" -e "$BENCH/apps/frappe[test]"
	# test_commands runs `bench --site ...`; the bench CLI looks for config/pids to find the bench.
	mkdir -p "$BENCH/config/pids"
}

# Kept inside PILOT_HOME so the bench cache carries it and a warm run needs no uv.
install_bench_cli() {
	uv venv --quiet "$PILOT_HOME/tools/bench"
	uv pip install --quiet --python "$PILOT_HOME/tools/bench/bin/python" frappe-bench
	ln -sf "$PILOT_HOME/tools/bench/bin/bench" "$PILOT_HOME/bin/bench"
}

configure_sites() {
	local common="$BENCH/sites/common_site_config.json"
	jq --arg pw "$DB_ROOT_PASSWORD" \
		'. + {root_login: "root", root_password: $pw, admin_password: "admin", server_script_enabled: 1}' \
		"$common" > "$common.tmp"
	mv "$common.tmp" "$common"
}

# The cached bench was built from another commit: move its frappe checkout to this one.
update_frappe_checkout() {
	git -C "$BENCH/apps/frappe" fetch -q --depth 1 "$FRAPPE_SRC" HEAD
	git -C "$BENCH/apps/frappe" checkout -q -f FETCH_HEAD
	git -C "$BENCH/apps/frappe" clean -q -fd
}

create_site() {
	pilot -b ci frappe new-site test_site \
		--db-type mariadb \
		--db-host 127.0.0.1 \
		--db-name test_frappe \
		--db-password test_frappe \
		--db-root-username root \
		--db-root-password "$DB_ROOT_PASSWORD" \
		--admin-password admin
	local config="$BENCH/sites/test_site/site_config.json"
	jq '. + {
		allow_tests: 1,
		host_name: "http://test_site:8000",
		auto_email_id: "test@example.com",
		mail_server: "localhost",
		mail_port: 2525,
		mail_login: "test@example.com",
		mail_password: "test",
		disable_mail_smtp_authentication: 1,
		monitor: 1
	}' "$config" > "$config.tmp"
	mv "$config.tmp" "$config"
}

save_site_snapshot() {
	rm -rf "$SITE_SNAPSHOT"
	mkdir -p "$SITE_SNAPSHOT"
	docker exec mariadb mariadb-dump -u root -p"$DB_ROOT_PASSWORD" --single-transaction --hex-blob test_frappe > "$SITE_SNAPSHOT/dump.sql"
	cp -a "$BENCH/sites/test_site" "$SITE_SNAPSHOT/site"
	sql -e "DROP DATABASE test_frappe"
	rm -rf "$BENCH/sites/test_site"
}

# Load the snapshot into one database per test worker, in parallel.
restore_sites() {
	local pids=() status=0
	for worker in $(seq 1 "$WORKERS"); do
		local site=test_site db=test_frappe
		if [ "$worker" -gt 1 ]; then
			site="test_site_$worker"
			db="test_frappe_$worker"
		fi
		(
			sql <<-SQL
				CREATE DATABASE \`$db\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
				CREATE USER IF NOT EXISTS '$db'@'%' IDENTIFIED BY 'test_frappe';
				GRANT ALL ON \`$db\`.* TO '$db'@'%';
			SQL
			sql "$db" < "$SITE_SNAPSHOT/dump.sql"
			cp -a "$SITE_SNAPSHOT/site" "$BENCH/sites/$site"
			jq --arg db "$db" --arg host "http://$site:8000" \
				'. + {db_name: $db, db_user: $db, db_password: "test_frappe", host_name: $host}' \
				"$SITE_SNAPSHOT/site/site_config.json" > "$BENCH/sites/$site/site_config.json"
		) &
		pids+=($!)
		echo "127.0.0.1 $site" | sudo tee -a /etc/hosts > /dev/null
	done
	for pid in "${pids[@]}"; do
		wait "$pid" || status=1
	done
	return $status
}

start_bench() {
	pilot -b ci start > "$GITHUB_WORKSPACE/bench_start.log" 2>&1 &
}

wait_for_web() {
	timeout 120 bash -c 'until curl -fsS -o /dev/null http://test_site:8000/api/method/ping; do sleep 0.25; done'
}

if [ "${BENCH_HIT:-}" = "true" ]; then
	timed "Write bench.toml" write_bench_config
	timed "Update frappe checkout" update_frappe_checkout
else
	timed "System packages" install_system_packages
	timed "Install Pilot" install_pilot
	timed "Write bench.toml" write_bench_config
	timed "Wait for MariaDB" wait_for_database
	timed "pilot init" pilot -b ci init --skip-frontend
	timed "Test requirements" install_test_requirements
	timed "bench CLI" install_bench_cli
	timed "Chromium" pilot -b ci frappe setup-chrome
	timed "common_site_config" configure_sites
	echo "BENCH_READY=true" >> "$GITHUB_ENV"
fi

if [ "${SITE_HIT:-}" != "true" ] || [ ! -f "$SITE_SNAPSHOT/dump.sql" ]; then
	timed "Wait for MariaDB" wait_for_database
	timed "new-site test_site" create_site
	timed "Save site snapshot" save_site_snapshot
fi
# The processes do not need the sites to start, so start them while the sites load.
timed "pilot start" start_bench
timed "Wait for MariaDB" wait_for_database
timed "Restore sites" restore_sites
timed "Wait for web" wait_for_web
