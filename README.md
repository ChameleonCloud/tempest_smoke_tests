# CHI Tempest Smoke Tests

This repos contains configuration and tooling to execute tempest integration tests against production sites.


# Inputs

we assume that we start with a list of sites to test, such as uc_dev, uc_prod, kvm_prod, ...

To test a site, we need to provide the following config files:
* accounts.yaml file # this defines a list of non-admin users that tempest will use to connect to the site
* tempest.conf file  # this defines properties of the site that tempest needs to configure tests, such as what features are enabled/disabled, uuids of images and networks to use,...

And the following inputs to configure which tests to run:
* include_list # a text file, each line define a regex of tests to run
* exclude_list # a text file, each line defines a rexex of tests to exclude

the exclude list takes priority over the include list.


# execution flow

when we want to run tempest tests, we'll do the following

1. create a temporary tempest "workspace"
2. copy the provided accounts.yaml and tempest.conf files into the workspace (with minimal templating so that the corect paths are populated in tempest conf)
3. copy include_list and exclude_list into the workspace
4. 

# Running tests in GitHub Actions

Each site has its own workflow file, `.github/workflows/test_<site>.yaml`. All of them
call the shared `tempest_action.yaml`, so a site's file only holds its schedule,
config path and Slack channel.

* Production sites run nightly at 07:20 UTC. DEV@UC only runs manually.
* CHI@UC, CHI@TACC and KVM@TACC also run the image tests as a second job, which
  reports to the non-critical Slack channel.
* To run a site by hand, open its workflow in the Actions tab and click "Run workflow".
  You can pass a regex to run a subset of tests, and tick "Also run the image tests"
  on sites that have them.

## Pausing a site

To stop a site's tests, for example during maintenance, disable its workflow:
Actions tab → select the site's workflow → `⋯` → **Disable workflow**. Or from the CLI:

```sh
gh workflow disable test_chi_tacc_prod.yaml
gh workflow enable test_chi_tacc_prod.yaml
```

# accounts.yaml reauirements

Each site needs an `accounts.yaml.gpg` file, encrypted from a source `accounts.yaml` file.

The structure should be:
```yaml
---
- username: 'testuser-01'
  project_name: 'testing-01'
  password: password
  roles:
    - 'member'
    - 'reader'
- username: 'testuser-02'
  project_name: 'testing-02'
  password: password
  roles:
    - 'member'
    - 'reader'
- username: 'testuser-03'
  project_name: 'testing-03'
  password: password
  roles:
    - 'member'
    - 'reader'
- username: 'testuser-04'
  project_name: 'testing-04'
  password: password
  roles:
    - 'member'
    - 'reader'
```

As of tempest 46.1.0, we must set `project_name` instead of `tenant_name`, and
make sure `reader` and `member` roles are both included.

## Updating the secret for a site

To update `accounts.yaml` for a site, edit the plaintext file and re-encrypt it:

```sh
export SECRET_PASSPHRASE="<the passphrase>"
./crypt_secret.sh encrypt path/to/accounts.yaml path/to/accounts.yaml.gpg
```

Then commit the updated `accounts.yaml.gpg`. Never commit the plaintext `accounts.yaml`.

## Smoke-test history

GitHub deletes artifacts after 90 days. `.github/workflows/sync_history.yaml` copies each run's
CTRF report, `tempest.log` and subunit stream into a bucket on UC's object store
(`https://chi.uc.chameleoncloud.org:7480`). It runs after each smoke test workflow and looks
at every artifact that Github has so failed runs can self heal.

Format for stored runs:
```
night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt>.json         CTRF report
night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt>.log.gz       tempest.log
night=<YYYY-MM-DD>/suite=<slug>/<event>-<run_id>-<attempt>.subunit.gz   subunit stream
```

`night` is the UTC date the run was created. Every attempt of a re-run is kept, in the same folder
as the first attempt.

The bucket is `smoke-test-results`, in the `chameleon_smoke_tests` project on UC.
The workflow uses the repository secrets `UC_S3_ACCESS_KEY_ID` and `UC_S3_SECRET_ACCESS_KEY`.

You can use the Github workflow or run the underlying script locally for manual runs.

Local script usage:
```sh
python3 -I sync_history.py --repo ChameleonCloud/tempest_smoke_tests --dest ./history --dry-run
```

For an `s3://` destination, the script uses the AWS CLI. The AWS CLI should be configured with UC's endpoint, path-style addressing and the classic transfer client. 

Example configuration and run:
```sh
aws configure set endpoint_url https://chi.uc.chameleoncloud.org:7480 --profile smoke-history
aws configure set s3.addressing_style path --profile smoke-history
aws configure set s3.preferred_transfer_client classic --profile smoke-history
export AWS_PROFILE=smoke-history
eval "$(aws configure export-credentials --format env)"
python3 -I sync_history.py --repo ChameleonCloud/tempest_smoke_tests --dest s3://smoke-test-results --dry-run
```
