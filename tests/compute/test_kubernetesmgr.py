"""Unit tests of KubernetesManager.create_job: its volume mounts and labels.

They cover the regressions of issue FNNDSC/pfcon#162, a sub_path missing for copy and
delete jobs. They also cover the k8s-idiomatic label key `chrisproject.org/job-type`.

These tests need no live cluster: the loading of kubernetes.config is mocked, and
create_job only builds the V1Job in memory.
"""

import unittest
from unittest import mock

from pfcon.compute.abstractmgr import ManagerException


class TestKubernetesManagerCreateJob(unittest.TestCase):
    def _make_manager(self, config=None):
        from pfcon.compute.kubernetesmgr import KubernetesManager

        cfg = {"VOLUME_NAME": "storebase-pvc"}
        if config:
            cfg.update(config)

        with (
            mock.patch("pfcon.compute.kubernetesmgr.k_config.load_incluster_config"),
            mock.patch("pfcon.compute.kubernetesmgr.k_client.CoreV1Api"),
            mock.patch("pfcon.compute.kubernetesmgr.k_client.BatchV1Api"),
        ):
            return KubernetesManager(cfg)

    def _resources(self):
        return {
            "number_of_workers": 1,
            "cpu_limit": 1000,
            "memory_limit": 300,
            "gpu_limit": 0,
        }

    def _get_vol_mounts(self, job):
        return job.spec.template.spec.containers[0].volume_mounts

    def test_output_mount_has_sub_path(self):
        """Regression for #162: outputdir_source becomes V1VolumeMount.sub_path.

        Copy and delete workers then see the job's files.
        """
        mgr = self._make_manager()
        mounts = {
            "inputdir_source": None,
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-1",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img", ["python"], "jid-1-delete", self._resources(), [], None, None, mounts
        )

        vms = self._get_vol_mounts(job)
        outmount = next(vm for vm in vms if vm.mount_path == "/share/outgoing")
        self.assertEqual(outmount.sub_path, "key-jid-1")
        self.assertEqual(outmount.name, "storebase")

    def test_inputdir_none_means_no_mount(self):
        """inputdir_source=None => no input volume mount."""
        mgr = self._make_manager()
        mounts = {
            "inputdir_source": None,
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-2",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img", ["python"], "jid-2-upload", self._resources(), [], None, None, mounts
        )

        vms = self._get_vol_mounts(job)
        self.assertFalse(any(vm.mount_path == "/share/incoming" for vm in vms))

    def test_inputdir_empty_string_mounts_volume_root(self):
        """Regression: the fslink copy's inputdir_source='' mounts the whole PVC root.

        The input mount must be there, with no sub_path (sub_path=None).
        """
        mgr = self._make_manager()
        mounts = {
            "inputdir_source": "",
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-3",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img", ["python"], "jid-3-copy", self._resources(), [], None, None, mounts
        )

        vms = self._get_vol_mounts(job)
        inmount = next((vm for vm in vms if vm.mount_path == "/share/incoming"), None)
        self.assertIsNotNone(inmount, "input mount must be present")
        self.assertIsNone(inmount.sub_path, "must mount PVC root, no sub_path")
        self.assertEqual(inmount.name, "storebase")

    def test_inputdir_subpath(self):
        """Non-empty inputdir_source => sub_path on the input mount."""
        mgr = self._make_manager()
        mounts = {
            "inputdir_source": "key-jid-4/incoming",
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-4",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img", ["python"], "jid-4", self._resources(), [], None, None, mounts
        )

        vms = self._get_vol_mounts(job)
        inmount = next(vm for vm in vms if vm.mount_path == "/share/incoming")
        self.assertEqual(inmount.sub_path, "key-jid-4/incoming")

    def test_empty_outputdir_source_raises(self):
        """Refuse an empty outputdir_source ('' or None): never submit such a Job.

        Kubernetes ignores an empty subPath, so the whole PVC root would cover
        /share/outgoing. That would expose every job's data to the container.
        """
        mgr = self._make_manager()
        for bad_value in ("", None):
            with self.subTest(outputdir_source=bad_value):
                mounts = {
                    "inputdir_source": None,
                    "inputdir_target": "/share/incoming",
                    "outputdir_source": bad_value,
                    "outputdir_target": "/share/outgoing",
                }
                with self.assertRaises(ManagerException) as cm:
                    mgr.create_job(
                        "img",
                        ["python"],
                        "jid-bad",
                        self._resources(),
                        [],
                        None,
                        None,
                        mounts,
                    )
                self.assertEqual(cm.exception.status_code, 500)
                self.assertIn("outputdir_source", str(cm.exception))

    def test_job_type_label_uses_k8s_convention(self):
        """The Kubernetes label key is `chrisproject.org/job-type`.

        It is not Docker's `org.chrisproject.job_type`.
        """
        mgr = self._make_manager()
        mounts = {
            "inputdir_source": None,
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-5",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img",
            ["python"],
            "jid-5-copy",
            self._resources(),
            [],
            None,
            None,
            mounts,
            extra_labels={"job_type": "copy"},
        )
        labels = job.spec.template.metadata.labels
        self.assertIn("chrisproject.org/job-type", labels)
        self.assertEqual(labels["chrisproject.org/job-type"], "copy")
        self.assertNotIn("org.chrisproject.job_type", labels)
        self.assertNotIn("job_type", labels)

    def test_gpu_limit_is_a_string(self):
        """A GPU job builds and serializes, with its limit as a string.

        Since kubernetes 37, resource limits take strings only, and an int raises a
        ValidationError.
        """
        from kubernetes.client import ApiClient

        mgr = self._make_manager()
        mounts = {
            "inputdir_source": "key-jid-6/incoming",
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-6/outgoing",
            "outputdir_target": "/share/outgoing",
        }
        resources = dict(self._resources(), gpu_limit=2)
        job = mgr.create_job(
            "img", ["python"], "jid-6", resources, [], None, None, mounts
        )
        limits = job.spec.template.spec.containers[0].resources.limits
        self.assertEqual(limits["nvidia.com/gpu"], "2")
        body = ApiClient().sanitize_for_serialization(job)
        self.assertEqual(
            body["spec"]["template"]["spec"]["containers"][0]["resources"],
            {"limits": {"memory": "300Mi", "cpu": "1000m", "nvidia.com/gpu": "2"}},
        )

    def test_a_restartable_job_serializes(self):
        """The API server gets the whole policy of a copy, upload or delete job.

        An evicted pod is replaced without end. A pod that was deleted or killed is, 3
        times. The job of a worker that fails, with exit code 1, has failed.
        """
        from kubernetes.client import ApiClient

        mounts = {
            "inputdir_source": None,
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-9",
            "outputdir_target": "/share/outgoing",
        }
        job = self._make_manager().create_job(
            "img", ["python"], "jid-9-copy", self._resources(), [], None, None, mounts,
            restartable=True,
        )  # fmt: skip
        spec = ApiClient().sanitize_for_serialization(job)["spec"]
        evicted = {"type": "DisruptionTarget", "status": "True"}
        self.assertEqual(
            spec["podFailurePolicy"],
            {
                "rules": [
                    {"action": "Ignore", "onPodConditions": [evicted]},
                    {
                        "action": "FailJob",
                        "onExitCodes": {"operator": "In", "values": [1]},
                    },
                ]
            },
        )
        self.assertEqual(spec["backoffLimit"], 3)
        self.assertEqual(spec["template"]["spec"]["restartPolicy"], "Never")
        # the default: a pod is replaced once it has ended, never while it runs
        self.assertNotIn("podReplacementPolicy", spec)

    def test_every_option_serializes(self):
        """A plugin job with every option builds and serializes with every field.

        The typed models of kubernetes 37 refuse a value of the wrong type. pfcon's
        tests would otherwise meet it only in a cluster. A field that the serializer
        dropped would weaken the pod's security, or let a failed plugin run again.
        """
        from kubernetes.client import ApiClient

        from pfcon.compute.container_user import ContainerUser
        from pfcon.compute.memsize import Memsize

        mgr = self._make_manager(
            {
                "JOB_LABELS": {"org.chrisproject.pfcon_dev": "job"},
                "NODE_SELECTOR": {"gpu": "1"},
                "IMAGE_PULL_SECRETS": ["regcred", "other"],
                "SHM_SIZE": Memsize(64),
            }
        )
        user = ContainerUser.parse("1000:2000")
        mounts = {
            "inputdir_source": "",
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-8/outgoing",
            "outputdir_target": "/share/outgoing",
        }
        resources = dict(self._resources(), number_of_workers=3, gpu_limit=1)
        job = mgr.create_job(
            "img",
            ["python", "x"],
            "jid-8",
            resources,
            ["A=x=y", "B="],
            user.get_uid(),
            user.get_gid(),
            mounts,
            extra_labels={"job_type": "plugin"},
        )
        body = ApiClient().sanitize_for_serialization(job)
        spec = body["spec"]
        self.assertEqual(
            {
                key: spec[key]
                for key in (
                    "parallelism",
                    "completions",
                    "backoffLimit",
                    "ttlSecondsAfterFinished",
                    "activeDeadlineSeconds",
                )
            },
            {
                "parallelism": 3,
                "completions": 3,
                "backoffLimit": 0,
                "ttlSecondsAfterFinished": 86400,
                "activeDeadlineSeconds": 604800,
            },
        )
        self.assertNotIn("podFailurePolicy", spec)
        pod = spec["template"]["spec"]
        self.assertEqual(pod["restartPolicy"], "Never")
        self.assertEqual(pod["nodeSelector"], {"gpu": "1"})
        self.assertEqual(
            pod["imagePullSecrets"], [{"name": "regcred"}, {"name": "other"}]
        )
        self.assertIn(
            {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}},
            pod["volumes"],
        )
        container = pod["containers"][0]
        self.assertEqual(
            container["env"],
            [{"name": "A", "value": "x=y"}, {"name": "B", "value": ""}],
        )
        self.assertEqual(
            container["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
                "runAsUser": 1000,
                "runAsGroup": 2000,
            },
        )
        # the input is read-only, and its '' source mounts the whole volume: no subPath
        self.assertEqual(
            container["volumeMounts"],
            [
                {"mountPath": "/share/incoming", "name": "storebase", "readOnly": True},
                {
                    "mountPath": "/share/outgoing",
                    "name": "storebase",
                    "subPath": "key-jid-8/outgoing",
                    "readOnly": False,
                },
                {"mountPath": "/dev/shm", "name": "dshm"},
            ],
        )
        self.assertEqual(container["resources"]["limits"]["nvidia.com/gpu"], "1")

    def test_job_labels_reach_the_pod_template(self):
        """JOB_LABELS label the pod template, and so the Job too.

        The API server copies a template's labels to a Job that has none.
        """
        mgr = self._make_manager({"JOB_LABELS": {"org.chrisproject.pfcon_dev": "job"}})
        mounts = {
            "inputdir_source": None,
            "inputdir_target": "/share/incoming",
            "outputdir_source": "key-jid-7",
            "outputdir_target": "/share/outgoing",
        }
        job = mgr.create_job(
            "img",
            ["python"],
            "jid-7-copy",
            self._resources(),
            [],
            None,
            None,
            mounts,
            extra_labels={"job_type": "copy"},
        )
        labels = job.spec.template.metadata.labels
        self.assertEqual(labels["org.chrisproject.pfcon_dev"], "job")
        self.assertEqual(labels["chrisproject.org/job-type"], "copy")


if __name__ == "__main__":
    unittest.main()
