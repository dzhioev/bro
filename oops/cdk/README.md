# bro-oops-cdk

`bro-oops-cdk` is the AWS CDK construct library for the platform and services `bro-oops` deploys.
Install it in the environment a CDK app synthesizes in;
`bro-oops` itself, with its persona, `infra` toolset, and deployment configuration, runs without the CDK.

## Constructs

Every stack reads its names from the typed configuration `bro.oops.config.resolve()` returns (`../README.md`, "Deployment configuration").

`PlatformStack` creates the shared VPC, ECS cluster, ALB, HTTPS listener, wildcard certificate, and Route 53 lookup.
One app deploys it;
every app carrying a service on that platform finds it instead, so a service and its platform need not live in the same CDK app.
Tests can pass `HostedZoneReference` to synthesize without an AWS context lookup.

Service stacks take the platform's VPC, cluster, hosted zone, load balancer, and HTTPS listener as a `PlatformHandles` value.
`PlatformHandles.lookup()` finds the VPC and ALB by their CloudFormation stack tag, the ECS cluster by its configured name, the hosted zone by domain, and the HTTPS listener by port.
A service assertion test can inject `PlatformStack.handles` or a `PlatformHandles` fixture instead of resolving those lookups.

`RepositoryStack` creates one configured ECR repository while preserving its configured construct id.
`ImageBuildStack` creates the configured CodeBuild project, grants it pushes to every configured repository, and reads the checkout-relative buildspec and image-build script paths from the same credential.
A private source needs a GitHub identity:
`connection_name` has the stack create a connection, `connection_arn` points the project at one that already exists, and neither leaves a public source unauthenticated.
The project names its connection through the source's `Auth` block rather than through a CodeBuild source credential, which is a single default per account and region and so cannot serve two image-build stacks.

`TrailsServerStack` owns the Aurora PostgreSQL writer and standby, the retained DynamoDB tables and S3 spillover bucket, and the Fargate service, ALB rule, and DNS record.
Aurora takes connections only from the service security group;
tasks authenticate to the writer with IAM and verify its TLS certificate.
Automated backups provide point-in-time recovery, and the AWS Backup plan stores weekly and monthly snapshots in a retained vault.
The backup selection waits for ECS to stabilize, so a failed first rollout can roll back its new vault without orphaning it.
Restore to a new cluster when recovering a snapshot.

The service waits for the role bootstrap and the transition tables before starting tasks.
The bootstrap uses the generated master credential through the Data API and probes the master's login after granting IAM authentication to the server role.
The transition resource retains its physical id on updates and drops its tables only on removal.
The PostgreSQL store configuration nests the DynamoDB configuration until cutover and retirement;
the standalone legacy parameter remains available to the previous image for deployment rollback.
