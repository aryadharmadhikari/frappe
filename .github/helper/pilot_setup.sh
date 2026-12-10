#!/usr/bin/env bash
# Set up a Pilot bench for the server tests and time each phase.
# Inputs (env): FRAPPE_SRC, PILOT_SHA, PILOT_HOME, DB_ROOT_PASSWORD, WORKERS, RUNNER_TEMP.
set -euo pipefail

BENCH="$PILOT_HOME/benches/ci"
TIMINGS="$RUNNER_TEMP/timings.tsv"

timed() {
	local name=$1
	shift
	local start end status=0
	start=$(date +%s%N)
	echo "::group::$name"
	"$@" || status=$?
	echo "::endgroup::"
	end=$(date +%s%N)
	printf '%s\t%d\n' "$name" $(((end - start) / 1000000)) >> "$TIMINGS"
	return $status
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
	pilot --version || true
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

wait_for_database() {
	timeout 90 bash -c "until mariadb-admin ping -h 127.0.0.1 -u root -p'$DB_ROOT_PASSWORD' --silent; do sleep 1; done"
}

install_test_requirements() {
	uv pip install --quiet --python "$BENCH/env/bin/python" -e "$BENCH/apps/frappe[test]"
	# test_commands runs `bench --site ...`; the bench CLI looks for config/pids to find the bench.
	uv tool install --quiet frappe-bench
	mkdir -p "$BENCH/config/pids"
}

configure_sites() {
	local common="$BENCH/sites/common_site_config.json"
	jq --arg pw "$DB_ROOT_PASSWORD" \
		'. + {root_login: "root", root_password: $pw, admin_password: "admin", server_script_enabled: 1}' \
		"$common" > "$common.tmp"
	mv "$common.tmp" "$common"
}

create_site() {
	echo "127.0.0.1 test_site" | sudo tee -a /etc/hosts > /dev/null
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

create_worker_sites() {
	[ "$WORKERS" -gt 1 ] || return 0
	local dump="$RUNNER_TEMP/test_site.sql.gz"
	pilot -b ci frappe --site test_site backup --backup-path-db "$dump"
	for worker in $(seq 2 "$WORKERS"); do
		local site="test_site_$worker"
		echo "127.0.0.1 $site" | sudo tee -a /etc/hosts > /dev/null
		pilot -b ci frappe new-site "$site" \
			--db-type mariadb \
			--db-host 127.0.0.1 \
			--db-name "test_frappe_$worker" \
			--db-password test_frappe \
			--db-root-username root \
			--db-root-password "$DB_ROOT_PASSWORD" \
			--source-sql "$dump"
		jq -s --arg host "http://$site:8000" '.[1] + .[0] + {host_name: $host}' \
			"$BENCH/sites/$site/site_config.json" "$BENCH/sites/test_site/site_config.json" > "$RUNNER_TEMP/site_config.json"
		mv "$RUNNER_TEMP/site_config.json" "$BENCH/sites/$site/site_config.json"
	done
}

start_bench() {
	pilot -b ci start > "$GITHUB_WORKSPACE/bench_start.log" 2>&1 &
	timeout 120 bash -c 'until curl -fsS -o /dev/null http://test_site:8000/api/method/ping; do sleep 1; done'
}

timed "System packages" install_system_packages
timed "Install Pilot" install_pilot
timed "Write bench.toml" write_bench_config
timed "Wait for MariaDB" wait_for_database
timed "pilot init" pilot -b ci init --skip-frontend
timed "Test requirements + bench CLI" install_test_requirements
timed "Chromium" pilot -b ci frappe setup-chrome
timed "common_site_config" configure_sites
timed "new-site test_site" create_site
timed "Worker sites" create_worker_sites
timed "pilot start" start_bench
