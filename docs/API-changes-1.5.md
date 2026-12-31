# API changes from 1.4 to 1.5

Scripts, CI pipelines and webhooks that use one of the routes below must be changed for molior 1.5.
All other `/api` and `/api2` routes of 1.4 have the same method and path in 1.5.

`{project}`, `{version}` and `{name}` are names, for example `/api2/project/myproject/1.0/lock`. The old routes
mostly used database ids.

## Moved

All replacements already exist in 1.4, so clients can be changed before the upgrade.

| 1.4 | 1.5 |
|---|---|
| `GET /api/builds/{build_id}` | `GET /api/build/{build_id}` |
| `PUT /api/builds/{build_id}` | `PUT /api2/build/{build_id}` |
| `POST /api/mirror` | `POST /api2/mirror` |
| `GET /api/mirror/{name}/{version}` | `GET /api2/mirror/{name}/{version}` |
| `DELETE /api/mirror/{id}` | `DELETE /api2/mirror/{name}/{version}` |
| `DELETE /api/projects/{project_id}` | `DELETE /api2/projectbase/{project}` |
| `POST /api/projects/{project_id}/versions` | `POST /api2/projectbase/{project}/versions` |
| `GET /api/projectversions/{projectversion_id}` | `GET /api2/project/{project}/{version}` |
| `PUT /api/projectversions/{projectversion_id}/mark-delete` | `DELETE /api2/project/{project}/{version}` |
| `POST /api/projectversions/{projectversion_id}/lock` | `POST /api2/project/{project}/{version}/lock` |
| `POST /api/projectversions/{projectversion_id}/overlay` | `POST /api2/project/{project}/{version}/overlay` |
| `POST /api/projectversions/{projectversion_id}/dependency` | `POST /api2/project/{project}/{version}/dependencies` |
| `DELETE /api/projectversions/{projectversion_id}/dependency` | `DELETE /api2/project/{project}/{version}/dependency/{dependency_name}/{dependency_version}` |
| `DELETE /api/projectversions/{projectversion_id}/repositories/{sourcerepository_id}` | `DELETE /api2/project/{project}/{version}/repository/{sourcerepository_id}` |
| `POST /api/repositories` | `POST /api2/project/{project}/{version}/repositories` |
| `GET /api/repositories/{repository_id}` | `GET /api2/repository/{repository_id}` |
| `GET /api/users/{user_id}` | `GET /api2/user/{username}` |

Changes in the request body, compared with the old route:

| 1.5 route | Body |
|---|---|
| `POST /api2/mirror` | the fields are renamed: `name` → `mirrorname`, `version` → `mirrorversion`, `url` → `mirrorurl`, `distribution` → `mirrordist`, `components` (list) → `mirrorcomponents` (string), `keys` (list) → `mirrorkeyids` (string), `keyserver` → `mirrorkeyserver`, `armored_key_url` → `mirrorkeyurl`, `download_sources` → `mirrorsrc`, `download_installer` → `mirrorinst`. `mirrortype` (`"1"` base mirror, `"2"` APT repository mirror) replaces `is_basemirror`, and `basemirror` (a name, `<mirror>/<version>`) replaces `basemirror_id` |
| `POST /api2/project/{project}/{version}/dependencies` | `dependency` (a name, `<project>/<version>`) replaces `dependency_id` |
| `POST /api2/project/{project}/{version}/repositories` | `url` and `architectures` are required. A repository is always added to a project version, it cannot be created on its own any more. A build is started unless `startbuild` is `false` |

## Removed

- **Build hooks** (build notifications):
  - `GET`, `POST /api/hooks`
  - `PUT`, `DELETE /api/hooks/{hook_id}`
  - `GET /api2/project/{project}/{version}/repository/{sourcerepository_id}/hooks`
  - `POST /api2/project/{project}/{version}/repository/{sourcerepository_id}/hook`
  - `PUT`, `DELETE /api2/project/{project}/{version}/repository/{sourcerepository_id}/hook/{hook_id}`
- **GitLab and Bitbucket webhooks**:
  - `POST /api/build/gitlab`
  - `POST /api/build/bitbucket`

To start builds from a git hosting service or a CI pipeline, call `POST /api/build` with a token in the `X-MoliorToken` header:

```json
{
  "repository": "https://git.example.com/group/repo.git",
  "git_ref": "0123456789abcdef0123456789abcdef01234567",
  "git_branch": "main"
}
```

`repository` must be the URL of the source repository in molior. The body that GitLab and Bitbucket send with their
webhooks is not understood by this route.
