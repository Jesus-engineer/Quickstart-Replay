import os
import tempfile
import unittest
from pathlib import Path

from quickstart_replay.compose_policy import (
    ComposePolicyError,
    ExistingDockerResources,
    evaluate_compose_policy,
    normalize_image_ref,
)


def _config(
    services: dict[str, object] | None = None,
    *,
    networks: dict[str, object] | None = None,
    volumes: dict[str, object] | None = None,
    secrets: dict[str, object] | None = None,
    configs: dict[str, object] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"services": {} if services is None else services}
    if networks is not None:
        payload["networks"] = networks
    if volumes is not None:
        payload["volumes"] = volumes
    if secrets is not None:
        payload["secrets"] = secrets
    if configs is not None:
        payload["configs"] = configs
    return payload


class ComposePolicyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.checkout = self.base / "repo"
        self.checkout.mkdir()
        (self.checkout / "src").mkdir()
        (self.checkout / "app").mkdir()
        (self.checkout / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (self.checkout / "app" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (self.checkout / "secret.txt").write_text("top-secret\n", encoding="utf-8")
        (self.checkout / "config.yaml").write_text("key: value\n", encoding="utf-8")
        self.sibling = self.base / "repo-sibling"
        self.sibling.mkdir()
        (self.sibling / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (self.sibling / "secret.txt").write_text("sibling-secret\n", encoding="utf-8")
        (self.sibling / "config.yaml").write_text("key: sibling\n", encoding="utf-8")

    def evaluate(
        self,
        config: object,
        *,
        existing: ExistingDockerResources | None = None,
    ) -> list[str]:
        return evaluate_compose_policy(config, self.checkout, existing)


class Rule1HostNetworkTests(ComposePolicyTestCase):
    def test_blocks_service_network_mode_host(self) -> None:
        reasons = self.evaluate(_config({"web": {"network_mode": "host"}}))
        self.assertEqual(reasons, ["service web: network_mode uses host network"])

    def test_allows_service_network_mode_bridge_and_none(self) -> None:
        existing = ExistingDockerResources(networks=frozenset({"bridge", "none"}))
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {"network_mode": "bridge"},
                    "worker": {"network_mode": "none"},
                }),
                existing=existing,
            ),
            [],
        )

    def test_blocks_build_network_host(self) -> None:
        reasons = self.evaluate(
            _config({"web": {"build": {"context": str(self.checkout), "network": "host"}}})
        )
        self.assertEqual(reasons, ["service web: build.network uses host network"])

    def test_allows_build_network_default(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({"web": {"build": {"context": str(self.checkout), "network": "default"}}})
            ),
            [],
        )

    def test_blocks_build_entitlements_network_host(self) -> None:
        reasons = self.evaluate(
            _config({
                "web": {"build": {"context": str(self.checkout), "entitlements": ["network.host"]}}
            })
        )
        self.assertEqual(reasons, ["service web: build.entitlements requests network.host"])

    def test_allows_build_without_host_entitlement(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({"web": {"build": {"context": str(self.checkout), "entitlements": []}}})
            ),
            [],
        )


class Rule2PrivilegedTests(ComposePolicyTestCase):
    def test_blocks_service_privileged(self) -> None:
        reasons = self.evaluate(_config({"web": {"privileged": True}}))
        self.assertEqual(reasons, ["service web: privileged is enabled"])

    def test_allows_service_privileged_false(self) -> None:
        self.assertEqual(self.evaluate(_config({"web": {"privileged": False}})), [])

    def test_blocks_post_start_privileged(self) -> None:
        reasons = self.evaluate(
            _config({"web": {"post_start": [{"command": ["echo", "hi"], "privileged": True}]}})
        )
        self.assertEqual(reasons, ["service web: post_start uses privileged"])

    def test_allows_post_start_unprivileged(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({"web": {"post_start": [{"command": ["echo", "hi"], "privileged": False}]}})
            ),
            [],
        )

    def test_blocks_pre_stop_privileged(self) -> None:
        reasons = self.evaluate(
            _config({"web": {"pre_stop": [{"command": ["echo", "bye"], "privileged": True}]}})
        )
        self.assertEqual(reasons, ["service web: pre_stop uses privileged"])

    def test_allows_pre_stop_unprivileged(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({"web": {"pre_stop": [{"command": ["echo", "bye"]}]}})
            ),
            [],
        )

    def test_blocks_build_privileged(self) -> None:
        reasons = self.evaluate(
            _config({"web": {"build": {"context": str(self.checkout), "privileged": True}}})
        )
        self.assertEqual(reasons, ["service web: build.privileged is enabled"])

    def test_allows_build_privileged_false(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({"web": {"build": {"context": str(self.checkout), "privileged": False}}})
            ),
            [],
        )

    def test_blocks_build_entitlements_security_insecure(self) -> None:
        reasons = self.evaluate(
            _config({
                "web": {
                    "build": {
                        "context": str(self.checkout),
                        "entitlements": ["security.insecure"],
                    },
                },
            })
        )
        self.assertEqual(reasons, ["service web: build.entitlements requests security.insecure"])


class Rule3DockerSocketTests(ComposePolicyTestCase):
    def test_blocks_docker_socket_and_parent_mounts(self) -> None:
        for source in (
            "/var/run/docker.sock",
            "/run/docker.sock",
            "/var/run",
            "/var",
            "/run",
            "/",
            "//var/run/./docker.sock/",
        ):
            with self.subTest(source=source):
                reasons = self.evaluate(
                    _config({
                        "web": {
                            "volumes": [
                                {"type": "bind", "source": source, "target": "/mnt/sock"},
                            ],
                        },
                    })
                )
                self.assertIn("service web: volumes mounts Docker socket", reasons)

    def test_blocks_use_api_socket(self) -> None:
        reasons = self.evaluate(_config({"web": {"use_api_socket": True}}))
        self.assertEqual(reasons, ["service web: use_api_socket is enabled"])

    def test_allows_use_api_socket_false(self) -> None:
        self.assertEqual(self.evaluate(_config({"web": {"use_api_socket": False}})), [])

    def test_allows_bind_mount_inside_checkout(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "volumes": [
                            {"type": "bind", "source": str(self.checkout / "src"), "target": "/app"},
                        ],
                    },
                })
            ),
            [],
        )


class Rule4BindMountsAndVolumeDeviceTests(ComposePolicyTestCase):
    def test_blocks_bind_mount_with_relative_and_tilde_paths(self) -> None:
        for source in (".", "./src", "~/x", "~/.ssh", "../repo-sibling"):
            with self.subTest(source=source):
                reasons = self.evaluate(
                    _config({
                        "web": {
                            "volumes": [
                                {"type": "bind", "source": source, "target": "/app"},
                            ],
                        },
                    })
                )
                self.assertEqual(
                    reasons,
                    ["service web: volumes bind mount resolves outside checkout"],
                )

    def test_blocks_bind_mount_to_sibling_with_same_prefix(self) -> None:
        reasons = self.evaluate(
            _config({
                "web": {
                    "volumes": [
                        {"type": "bind", "source": str(self.sibling), "target": "/app"},
                    ],
                },
            })
        )
        self.assertEqual(reasons, ["service web: volumes bind mount resolves outside checkout"])

    def test_allows_bind_mount_inside_checkout_by_absolute_path(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "volumes": [
                            {"type": "bind", "source": str(self.checkout), "target": "/repo"},
                            {"type": "bind", "source": str(self.checkout / "src"), "target": "/app2"},
                            {"type": "volume", "source": "data", "target": "/data"},
                            {"type": "tmpfs", "target": "/tmp"},
                        ],
                    },
                })
            ),
            [],
        )

    def test_blocks_bind_mount_through_symlink_pointing_outside_checkout(self) -> None:
        escape_link = self.checkout / "escape"
        try:
            os.symlink(self.sibling, escape_link, target_is_directory=True)
        except OSError as error:
            if os.name == "nt":
                self.skipTest(f"symlink creation requires privileges on Windows: {error}")
            raise

        reasons = self.evaluate(
            _config({
                "web": {
                    "volumes": [
                        {"type": "bind", "source": str(escape_link), "target": "/app"},
                    ],
                },
            })
        )
        self.assertEqual(reasons, ["service web: volumes bind mount resolves outside checkout"])

    def test_blocks_volume_driver_opts_device_absolute_local_path(self) -> None:
        reasons = self.evaluate(
            _config(
                volumes={
                    "hostdata": {
                        "driver": "local",
                        "driver_opts": {
                            "type": "none",
                            "o": "bind",
                            "device": "/etc/hosts",
                        },
                    },
                }
            )
        )
        self.assertEqual(reasons, ["volume hostdata: driver_opts.device uses an absolute local path"])

    def test_blocks_volume_driver_opts_device_docker_socket(self) -> None:
        reasons = self.evaluate(
            _config(
                volumes={
                    "sock": {
                        "driver": "local",
                        "driver_opts": {
                            "type": "none",
                            "o": "bind",
                            "device": "/var/run/docker.sock",
                        },
                    },
                }
            )
        )
        self.assertIn("volume sock: driver_opts.device targets Docker socket", reasons)
        self.assertIn("volume sock: driver_opts.device uses an absolute local path", reasons)

    def test_allows_volume_driver_opts_device_non_local_path(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config(
                    volumes={
                        "cache": {
                            "driver": "local",
                            "driver_opts": {
                                "type": "tmpfs",
                                "device": "tmpfs",
                            },
                        },
                    }
                )
            ),
            [],
        )


class Rule6NamespacesAndContainerSharingTests(ComposePolicyTestCase):
    def test_blocks_host_namespaces(self) -> None:
        for field in ("pid", "ipc", "uts", "cgroup", "userns_mode"):
            with self.subTest(field=field):
                reasons = self.evaluate(_config({"web": {field: "host"}}))
                self.assertEqual(reasons, [f"service web: {field} uses host namespace"])

    def test_allows_non_host_namespaces_and_service_sharing(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "network_mode": "service:api",
                        "pid": "service:api",
                        "ipc": "service:api",
                        "cgroup": "private",
                        "volumes_from": ["service:api", "api:ro"],
                    },
                })
            ),
            [],
        )

    def test_blocks_container_namespace_sharing(self) -> None:
        for field in ("network_mode", "pid", "ipc"):
            with self.subTest(field=field):
                reasons = self.evaluate(_config({"web": {field: "container:other"}}))
                self.assertEqual(
                    reasons,
                    [f"service web: {field} shares another container namespace"],
                )

    def test_blocks_volumes_from_container(self) -> None:
        reasons = self.evaluate(_config({"web": {"volumes_from": ["container:other"]}}))
        self.assertEqual(reasons, ["service web: volumes_from references another container"])


class Rule7DevicesSecurityOptAndCapabilitiesTests(ComposePolicyTestCase):
    def test_blocks_devices(self) -> None:
        reasons = self.evaluate(_config({"web": {"devices": ["/dev/sda:/dev/xvdc:rwm"]}}))
        self.assertEqual(reasons, ["service web: devices is not allowed"])

    def test_allows_gpus_and_deploy_reservation_devices(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "gpus": "all",
                        "deploy": {
                            "resources": {
                                "reservations": {
                                    "devices": [
                                        {
                                            "driver": "nvidia",
                                            "count": 1,
                                            "capabilities": ["gpu"],
                                        },
                                    ],
                                },
                            },
                        },
                    },
                })
            ),
            [],
        )

    def test_blocks_device_cgroup_rules(self) -> None:
        reasons = self.evaluate(_config({"web": {"device_cgroup_rules": ["c 1:3 mr"]}}))
        self.assertEqual(reasons, ["service web: device_cgroup_rules is not allowed"])

    def test_blocks_security_opt_unconfined_and_label_disable(self) -> None:
        for opt in (
            "seccomp:unconfined",
            "seccomp=unconfined",
            "apparmor:unconfined",
            "apparmor=unconfined",
            "label:disable",
            "label=disable",
        ):
            with self.subTest(opt=opt):
                reasons = self.evaluate(_config({"web": {"security_opt": [opt]}}))
                self.assertEqual(reasons, ["service web: security_opt disables confinement"])

    def test_allows_safe_security_opt(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "security_opt": [
                            "no-new-privileges:true",
                            "no-new-privileges=true",
                            "no-new-privileges",
                            "label:level:s0:c100,c200",
                        ],
                    },
                })
            ),
            [],
        )

    def test_blocks_disallowed_cap_add_and_all(self) -> None:
        for cap in ("SYS_ADMIN", "CAP_SYS_ADMIN", "NET_ADMIN", "ALL", "CAP_ALL"):
            with self.subTest(cap=cap):
                reasons = self.evaluate(_config({"web": {"cap_add": [cap]}}))
                self.assertEqual(reasons, ["service web: cap_add requests disallowed capability"])

    def test_allows_default_capabilities_ipc_lock_and_sys_nice(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "cap_add": [
                            "NET_BIND_SERVICE",
                            "CAP_NET_BIND_SERVICE",
                            "IPC_LOCK",
                            "CAP_IPC_LOCK",
                            "SYS_NICE",
                            "CAP_SYS_NICE",
                            "CHOWN",
                            "AUDIT_WRITE",
                        ],
                    },
                })
            ),
            [],
        )


class Rule8BuildPathsSshSecretsAndConfigsTests(ComposePolicyTestCase):
    def test_blocks_build_context_disallowed_paths_and_schemes(self) -> None:
        for context in (
            ".",
            "./app",
            "~/repo",
            "../repo-sibling",
            str(self.sibling),
            "file:///etc",
            "FILE:///etc",
            "oci-layout:///home/ana/x",
            "OCI-LAYOUT:///home/ana/x",
            "docker-image://alpine:3.20",
            "service:api",
        ):
            with self.subTest(context=context):
                reasons = self.evaluate(_config({"web": {"build": {"context": context}}}))
                self.assertEqual(reasons, ["service web: build.context resolves outside checkout"])

    def test_blocks_build_context_ssh_forms(self) -> None:
        for context in (
            "ssh://git@github.com/example/repo.git",
            "SSH://git@github.com/example/repo.git",
            "git@github.com:example/repo.git",
            "alice@gitlab.example.com:team/repo.git",
        ):
            with self.subTest(context=context):
                reasons = self.evaluate(_config({"web": {"build": {"context": context}}}))
                self.assertEqual(reasons, ["service web: build.context uses SSH"])
                self.assertNotIn(context, "\n".join(reasons))

    def test_allows_build_context_absolute_and_remote_forms(self) -> None:
        for context in (
            str(self.checkout),
            str(self.checkout / "app"),
            "https://github.com/example/repo.git",
            "HTTPS://github.com/example/repo.git",
            "http://example.com/context.tar.gz",
            "HTTP://example.com/context.tar.gz",
            "git://github.com/example/repo.git",
            "GIT://github.com/example/repo.git",
            "github.com/example/repo",
            "GITHUB.COM/example/repo",
        ):
            with self.subTest(context=context):
                self.assertEqual(
                    self.evaluate(
                        _config({"web": {"build": {"context": context, "dockerfile": "Dockerfile"}}})
                    ),
                    [],
                )

    def test_blocks_build_dockerfile_outside_checkout_resolved_from_context(self) -> None:
        reasons = self.evaluate(
            _config({
                "web": {
                    "build": {
                        "context": str(self.checkout / "app"),
                        "dockerfile": "../../repo-sibling/Dockerfile",
                    },
                },
            })
        )
        self.assertEqual(reasons, ["service web: build.dockerfile resolves outside checkout"])

    def test_allows_build_dockerfile_resolved_from_context_inside_checkout(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "build": {
                            "context": str(self.checkout / "app"),
                            "dockerfile": "../Dockerfile",
                        },
                    },
                })
            ),
            [],
        )

    def test_blocks_absolute_and_parent_dockerfile_with_remote_context(self) -> None:
        for dockerfile in (
            "/etc/Dockerfile",
            str(self.checkout / "Dockerfile"),
            "../Dockerfile",
            "sub/../../Dockerfile",
        ):
            with self.subTest(dockerfile=dockerfile):
                reasons = self.evaluate(
                    _config({
                        "web": {
                            "build": {
                                "context": "https://github.com/example/repo.git",
                                "dockerfile": dockerfile,
                            },
                        },
                    })
                )
                self.assertEqual(
                    reasons,
                    ["service web: build.dockerfile resolves outside checkout"],
                )

    def test_allows_relative_dockerfile_with_remote_context(self) -> None:
        for dockerfile in ("Dockerfile", "docker/Dockerfile"):
            with self.subTest(dockerfile=dockerfile):
                self.assertEqual(
                    self.evaluate(
                        _config({
                            "web": {
                                "build": {
                                    "context": "https://github.com/example/repo.git",
                                    "dockerfile": dockerfile,
                                },
                            },
                        })
                    ),
                    [],
                )

    def test_blocks_build_additional_contexts_disallowed_paths_and_schemes(self) -> None:
        for ctx_val in (
            ".",
            "./src",
            "~/x",
            "../repo-sibling",
            str(self.sibling),
            "file:///etc",
            "FILE:///etc",
            "oci-layout:///home/ana/x",
            "OCI-LAYOUT:///home/ana/x",
        ):
            with self.subTest(ctx_val=ctx_val):
                reasons = self.evaluate(
                    _config({
                        "web": {
                            "build": {
                                "context": str(self.checkout),
                                "additional_contexts": {"extra": ctx_val},
                            },
                        },
                    })
                )
                self.assertEqual(
                    reasons,
                    ["service web: build.additional_contexts resolves outside checkout"],
                )

    def test_blocks_build_additional_contexts_ssh_forms(self) -> None:
        for ctx_val in (
            "ssh://git@github.com/example/repo.git",
            "SSH://git@github.com/example/repo.git",
            "git@github.com:example/repo.git",
            "deploy@server.example:org/repo.git",
        ):
            with self.subTest(ctx_val=ctx_val):
                reasons = self.evaluate(
                    _config({
                        "web": {
                            "build": {
                                "context": str(self.checkout),
                                "additional_contexts": {"extra": ctx_val},
                            },
                        },
                    })
                )
                self.assertEqual(
                    reasons,
                    ["service web: build.additional_contexts uses SSH"],
                )
                self.assertNotIn(ctx_val, "\n".join(reasons))

    def test_allows_build_additional_contexts_absolute_and_remote_forms(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "build": {
                            "context": str(self.checkout),
                            "additional_contexts": {
                                "local": str(self.checkout / "src"),
                                "img": "docker-image://alpine:3.20",
                                "img_upper": "DOCKER-IMAGE://alpine:3.20",
                                "svc": "service:api",
                                "svc_upper": "SERVICE:api",
                                "http": "http://example.com/context.tar.gz",
                                "http_upper": "HTTP://example.com/context.tar.gz",
                                "https": "https://github.com/example/repo.git",
                                "https_upper": "HTTPS://github.com/example/repo.git",
                                "git": "git://github.com/example/repo.git",
                                "git_upper": "GIT://github.com/example/repo.git",
                                "gh": "github.com/example/repo",
                                "gh_upper": "GITHUB.COM/example/repo",
                            },
                        },
                    },
                })
            ),
            [],
        )

    def test_blocks_build_ssh(self) -> None:
        for ssh_value in (["default"], {"default": ""}, "default"):
            with self.subTest(ssh_value=ssh_value):
                reasons = self.evaluate(
                    _config({"web": {"build": {"context": str(self.checkout), "ssh": ssh_value}}})
                )
                self.assertEqual(reasons, ["service web: build.ssh is not allowed"])

    def test_blocks_secret_and_config_files_outside_checkout_and_relative_or_tilde(self) -> None:
        for bad_secret, bad_config in (
            ("../repo-sibling/secret.txt", str(self.sibling / "config.yaml")),
            ("./secret.txt", "./config.yaml"),
            ("~/secret.txt", "~/config.yaml"),
            (".", "."),
        ):
            with self.subTest(bad_secret=bad_secret, bad_config=bad_config):
                reasons = self.evaluate(
                    _config(
                        secrets={"api_key": {"file": bad_secret}},
                        configs={"app_cfg": {"file": bad_config}},
                    )
                )
                self.assertEqual(
                    reasons,
                    [
                        "secret api_key: file resolves outside checkout",
                        "config app_cfg: file resolves outside checkout",
                    ],
                )

    def test_allows_secret_and_config_files_inside_checkout(self) -> None:
        self.assertEqual(
            self.evaluate(
                _config(
                    secrets={"api_key": {"file": str(self.checkout / "secret.txt")}},
                    configs={"app_cfg": {"file": str(self.checkout / "config.yaml")}},
                )
            ),
            [],
        )


class Rule9ProviderTests(ComposePolicyTestCase):
    def test_blocks_service_provider(self) -> None:
        reasons = self.evaluate(
            _config({"web": {"provider": {"type": "model", "options": {"model": "demo"}}}})
        )
        self.assertEqual(reasons, ["service web: provider is not allowed"])

    def test_allows_service_without_provider(self) -> None:
        self.assertEqual(self.evaluate(_config({"web": {"image": "nginx:1.27"}})), [])


class Rule10ForeignNamesTests(ComposePolicyTestCase):
    def test_blocks_colliding_container_name_and_allows_non_colliding(self) -> None:
        existing = ExistingDockerResources(containers=frozenset({"existing-db"}))
        self.assertEqual(
            self.evaluate(_config({"db": {"container_name": "existing-db"}}), existing=existing),
            ["service db: container_name collides with an existing container"],
        )
        self.assertEqual(
            self.evaluate(_config({"db": {"container_name": "fresh-db"}}), existing=existing),
            [],
        )

    def test_blocks_colliding_network_name_and_external_network(self) -> None:
        existing = ExistingDockerResources(networks=frozenset({"corp-net", "ext-net"}))
        reasons = self.evaluate(
            _config(
                networks={
                    "app": {"name": "corp-net"},
                    "ext-net": {"external": True},
                    "safe": {"name": "fresh-net"},
                }
            ),
            existing=existing,
        )
        self.assertEqual(
            reasons,
            [
                "network app: name collides with an existing network",
                "network ext-net: name collides with an existing network",
            ],
        )

    def test_blocks_network_mode_colliding_with_existing_network(self) -> None:
        existing = ExistingDockerResources(networks=frozenset({"corp-net"}))
        self.assertEqual(
            self.evaluate(_config({"web": {"network_mode": "corp-net"}}), existing=existing),
            ["service web: network_mode references an existing network"],
        )
        self.assertEqual(
            self.evaluate(_config({"web": {"network_mode": "fresh-net"}}), existing=existing),
            [],
        )

    def test_blocks_colliding_volume_name_and_external_volume(self) -> None:
        existing = ExistingDockerResources(volumes=frozenset({"prod-data", "ext-vol"}))
        reasons = self.evaluate(
            _config(
                volumes={
                    "data": {"name": "prod-data"},
                    "ext-vol": {"external": True},
                    "fresh": {"name": "fresh-vol"},
                }
            ),
            existing=existing,
        )
        self.assertEqual(
            reasons,
            [
                "volume data: name collides with an existing volume",
                "volume ext-vol: name collides with an existing volume",
            ],
        )


class Rule11ExistingImagesWithBuildTests(ComposePolicyTestCase):
    def test_normalize_image_ref_equivalences(self) -> None:
        self.assertEqual(normalize_image_ref("api"), "docker.io/library/api:latest")
        self.assertEqual(normalize_image_ref("api:latest"), "docker.io/library/api:latest")
        self.assertEqual(
            normalize_image_ref("docker.io/library/api:latest"),
            "docker.io/library/api:latest",
        )
        self.assertEqual(normalize_image_ref("org/api"), "docker.io/org/api:latest")
        self.assertEqual(normalize_image_ref("ghcr.io/org/api:1.0"), "ghcr.io/org/api:1.0")
        self.assertEqual(normalize_image_ref("localhost:5000/api"), "localhost:5000/api:latest")

    def test_blocks_build_service_image_colliding_across_normalized_forms(self) -> None:
        for existing_ref, config_ref in (
            ("docker.io/library/api:latest", "api"),
            ("api", "api:latest"),
            ("api:latest", "docker.io/library/api:latest"),
        ):
            with self.subTest(existing_ref=existing_ref, config_ref=config_ref):
                existing = ExistingDockerResources(images=frozenset({existing_ref}))
                reasons = self.evaluate(
                    _config({"web": {"build": {"context": str(self.checkout)}, "image": config_ref}}),
                    existing=existing,
                )
                self.assertEqual(
                    reasons,
                    ["service web: image collides with an existing image when build is set"],
                )

    def test_blocks_build_tags_colliding_with_existing_image(self) -> None:
        existing = ExistingDockerResources(images=frozenset({"api:latest"}))
        reasons = self.evaluate(
            _config({
                "web": {
                    "build": {
                        "context": str(self.checkout),
                        "tags": ["docker.io/library/api:latest"],
                    },
                },
            }),
            existing=existing,
        )
        self.assertEqual(
            reasons,
            ["service web: build.tags collides with an existing image"],
        )

    def test_allows_existing_image_when_service_has_no_build(self) -> None:
        existing = ExistingDockerResources(images=frozenset({"docker.io/library/api:latest"}))
        self.assertEqual(
            self.evaluate(_config({"web": {"image": "api"}}), existing=existing),
            [],
        )

    def test_allows_build_service_with_non_colliding_image_and_tags(self) -> None:
        existing = ExistingDockerResources(images=frozenset({"api:1.0"}))
        self.assertEqual(
            self.evaluate(
                _config({
                    "web": {
                        "build": {"context": str(self.checkout), "tags": ["api:2.0"]},
                        "image": "api:latest",
                    },
                }),
                existing=existing,
            ),
            [],
        )


class OrderingSecretsAndInvalidShapeTests(ComposePolicyTestCase):
    def test_reports_multiple_violations_in_stable_order_without_leaking_secrets(self) -> None:
        secret_token = "SUPER_SECRET_TOKEN_987654321"
        existing = ExistingDockerResources(
            containers=frozenset({secret_token}),
            networks=frozenset({secret_token}),
            volumes=frozenset({secret_token}),
            images=frozenset({f"docker.io/library/{secret_token.lower()}:latest"}),
        )
        config = _config(
            services={
                "z_svc": {
                    "network_mode": "host",
                    "privileged": True,
                    "container_name": secret_token,
                    "build": {
                        "context": f"../{secret_token}",
                        "ssh": [secret_token],
                    },
                    "image": secret_token.lower(),
                },
                "a_svc": {
                    "pid": "host",
                    "devices": [f"/dev/{secret_token}:/dev/null"],
                    "security_opt": ["seccomp:unconfined"],
                    "cap_add": ["SYS_ADMIN"],
                    "provider": {"type": secret_token},
                },
            },
            networks={"net1": {"name": secret_token}},
            volumes={"vol1": {"name": secret_token, "driver_opts": {"device": f"/{secret_token}"}}},
            secrets={"sec1": {"file": f"../{secret_token}"}},
            configs={"cfg1": {"file": f"../{secret_token}"}},
        )

        reasons = self.evaluate(config, existing=existing)

        self.assertEqual(
            reasons,
            [
                "service a_svc: pid uses host namespace",
                "service a_svc: devices is not allowed",
                "service a_svc: security_opt disables confinement",
                "service a_svc: cap_add requests disallowed capability",
                "service a_svc: provider is not allowed",
                "service z_svc: network_mode uses host network",
                "service z_svc: privileged is enabled",
                "service z_svc: build.context resolves outside checkout",
                "service z_svc: build.ssh is not allowed",
                "service z_svc: container_name collides with an existing container",
                "service z_svc: image collides with an existing image when build is set",
                "network net1: name collides with an existing network",
                "volume vol1: driver_opts.device uses an absolute local path",
                "volume vol1: name collides with an existing volume",
                "secret sec1: file resolves outside checkout",
                "config cfg1: file resolves outside checkout",
            ],
        )
        joined = "\n".join(reasons)
        self.assertNotIn(secret_token, joined)
        self.assertNotIn(secret_token.lower(), joined)
        self.assertNotIn(str(self.checkout), joined)

    def test_rejects_unexpected_json_shapes(self) -> None:
        invalid_configs: list[object] = [
            None,
            [],
            "not-a-dict",
            {},
            {"services": []},
            {"services": {"web": "not-a-dict"}},
            _config({"web": {"privileged": "yes"}}),
            _config({"web": {"use_api_socket": 1}}),
            _config({"web": {"network_mode": 123}}),
            _config({"web": {"post_start": "echo hi"}}),
            _config({"web": {"post_start": [{"privileged": "true"}]}}),
            _config({"web": {"volumes": "bad"}}),
            _config({"web": {"volumes": ["short:syntax"]}}),
            _config({"web": {"volumes": [{"type": "bind"}]}}),
            _config({"web": {"build": 123}}),
            _config({"web": {"build": {"context": ".", "entitlements": "network.host"}}}),
            _config({"web": {"build": {"context": ".", "additional_contexts": ["a=b"]}}}),
            _config({"web": {"build": {"context": ".", "tags": "api:latest"}}}),
            _config({"web": {"devices": "/dev/null"}}),
            _config({"web": {"device_cgroup_rules": "c 1:3 mr"}}),
            _config({"web": {"security_opt": "seccomp:unconfined"}}),
            _config({"web": {"cap_add": "SYS_ADMIN"}}),
            _config({"web": {"volumes_from": "container:other"}}),
            _config({"web": {"provider": "model"}}),
            _config(networks=[]),  # type: ignore[arg-type]
            _config(volumes={"v": "bad"}),
            _config(volumes={"v": {"driver_opts": "bad"}}),
            _config(secrets={"s": {"file": 123}}),
            _config(configs={"c": {"file": ""}}),
        ]
        for bad in invalid_configs:
            with self.subTest(bad=bad):
                with self.assertRaises(ComposePolicyError):
                    self.evaluate(bad)


if __name__ == "__main__":
    unittest.main()
