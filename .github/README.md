# Checking a release candidate

Use the **White Language Global Release Pipeline** with the `candidate`
operation. Give it a full commit SHA from `whitelanguage/white` and a published
stable `bootstrap_tag` with assets for the selected targets. The seed's source
tag must be a strict ancestor of the candidate.

```sh
gh workflow run release.yml --ref <release-workflow-ref> \
  -f operation=candidate -f source_sha=<white-commit-sha> -f bootstrap_tag=<seed-tag>
```

The default `platform=all` runs Windows x64, Linux x64 and Linux arm64.
To run both Linux targets without repeating Windows, use `-f platform=linux-native`.
For a single target, use `windows-x64`, `linux-x64` or `linux-arm64`.
`linux-native` is a candidate-only choice.

A fresh run records the downloaded seed's SHA-256 and compares it with the
published digest when available. It rebuilds the source history from that
seed and uses the normal installer, ZIP and tarball builders. The version
`0.0.0-candidate.<sha-prefix>` is stamped into
the compiler and filenames so the packages can be distinguished from a
release. There is no Git tag, GitHub Release or R2 upload.

The build runs the machine/White linker tests at O0, O2 and Oz. Separate jobs
download the finished packages, install or extract them and check the
delivered compiler against the build's SHA-256. They then move the bundled
toolchain out of the temporary installation and use an empty tool search path
to compile and run an executable and exercise shared-library FFI. Linux arm64
runs on a native runner. The `candidate-package-check-*` artifacts record
package and compiler hashes, the runner and glibc versions, and the test logs.
The runner's glibc version describes this test, it does not set a new runtime
minimum for the release.

### Resume after a failed candidate build

Set `source_run_id` to the previous candidate workflow run. Keep the same
`bootstrap_tag` and select the source SHA you want to check. Each platform
loads its own `candidate-bootstrap-*` Actions artifact and resumes from the
last completed Stage 2 on that source history. The published seed, staged
toolchain, checkpoint contents and source tree must match. If the requested
checkpoint is missing, expired or unusable, the job fails with a diagnostic.
Leave the run ID blank to start from the published seed.

Only the latest completed generation is uploaded, whether the bootstrap
finishes or fails. A runner loss or forced cancellation may prevent upload,
and a failure before the first completed Stage 2 has nothing to upload. The
artifacts expire after seven days. Resuming at the exact target still runs
the compiler fixed-point check and all package tests.
