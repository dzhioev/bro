# pyright: reportArgumentType=false
from typing import Optional

import boto3
from aws_cdk import (
  CfnOutput,
  Duration,
  RemovalPolicy,
  Stack,
  aws_dynamodb as dynamodb,
  aws_ec2 as ec2,
  aws_ecr as ecr,
  aws_ecs as ecs,
  aws_elasticloadbalancingv2 as elbv2,
  aws_iam as iam,
  aws_logs as logs,
  aws_route53 as route53,
  aws_route53_targets as targets,
  aws_s3 as s3,
  aws_ssm as ssm,
)
from constructs import Construct

from bro.oops.cdk.database_statements import DatabaseStatements
from bro.oops.cdk.platform import PlatformHandles
from bro.oops.cdk.trails_postgres import TrailsPostgres
from bro.oops.config import InfrastructureConfig
from bro.oops.postgres_bootstrap import bootstrap_statements
from bro.trails.server import dynamo as trails_dynamo
from bro.trails.transition_schema import CREATE_TRANSITION, DROP_TRANSITION

CONTAINER_PORT = 8004
LEGACY_STORE_CONFIG_PARAMETER = '/trails/store-config'
STORE_CONFIG_PARAMETER = '/trails/postgres-store-config'
_DATABASE = 'trails'
_SERVER_ROLE = 'trails_server'
TOKENS_PARAMETER = '/trails/tokens'
PLACEHOLDER_DIGEST = 'sha256:' + '0' * 64

_ATTRIBUTE_TYPES = {
  'string': dynamodb.AttributeType.STRING,
  'number': dynamodb.AttributeType.NUMBER,
}
_PROJECTION_TYPES = {
  'all': dynamodb.ProjectionType.ALL,
  'keys_only': dynamodb.ProjectionType.KEYS_ONLY,
}


def get_image_digest(repository_name: str, region: str) -> str:
  client = boto3.client('ecr', region_name=region)
  try:
    response = client.describe_images(
      repositoryName=repository_name,
      imageIds=[{'imageTag': 'latest'}],
    )
    return response['imageDetails'][0]['imageDigest']
  except (client.exceptions.ImageNotFoundException, client.exceptions.RepositoryNotFoundException):
    return PLACEHOLDER_DIGEST


def _attribute(attribute: trails_dynamo.DynamoAttribute) -> dynamodb.Attribute:
  return dynamodb.Attribute(name=attribute.name, type=_ATTRIBUTE_TYPES[attribute.type])


def _table(
  stack: Stack,
  construct_id: str,
  schema: trails_dynamo.DynamoTable,
) -> dynamodb.Table:
  table = dynamodb.Table(
    stack,
    construct_id,
    table_name=schema.name,
    partition_key=_attribute(schema.partition_key),
    sort_key=_attribute(schema.sort_key) if schema.sort_key is not None else None,
    billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
    removal_policy=RemovalPolicy.RETAIN,
  )
  for index in schema.indexes:
    table.add_global_secondary_index(
      index_name=index.name,
      partition_key=_attribute(index.partition_key),
      sort_key=_attribute(index.sort_key) if index.sort_key is not None else None,
      projection_type=_PROJECTION_TYPES[index.projection],
    )
  return table


class TrailsServerStack(Stack):
  def __init__(
    self,
    scope: Construct,
    infrastructure_config: InfrastructureConfig,
    *,
    platform: Optional[PlatformHandles] = None,
    image_digest: Optional[str] = None,
    **kwargs,
  ) -> None:
    config = infrastructure_config.trails
    repository_config = infrastructure_config.trails_repository
    super().__init__(scope, config.stack_name, **kwargs)

    if platform is None:
      platform = PlatformHandles.lookup(
        self,
        infrastructure_config.platform,
        infrastructure_config.delegated_subdomain,
      )

    repository = ecr.Repository.from_repository_name(
      self,
      'TrailsServerRepo',
      repository_config.repository_name,
    )
    digest = (
      get_image_digest(repository_config.repository_name, infrastructure_config.region)
      if image_digest is None
      else image_digest
    )

    trails_table = _table(
      self,
      'UniversalTrailsTable',
      trails_dynamo.TRAILS_TABLE,
    )
    steps_table = _table(
      self,
      'UniversalTrailStepsTable',
      trails_dynamo.STEPS_TABLE,
    )

    spillover_bucket = s3.Bucket(
      self,
      'TrailsSpilloverBucket',
      bucket_name=config.spillover_bucket_name.replace('{account}', self.account),
      removal_policy=RemovalPolicy.RETAIN,
    )

    legacy_config = {
      'backend': 'dynamo',
      'trails_table': trails_dynamo.TRAILS_TABLE.name,
      'steps_table': trails_dynamo.STEPS_TABLE.name,
      'uuid_index': trails_dynamo.UUID_INDEX,
      'bucket': spillover_bucket.bucket_name,
      'region': infrastructure_config.region,
    }
    legacy_parameter = ssm.StringParameter(
      self,
      'TrailsStoreConfig',
      parameter_name=LEGACY_STORE_CONFIG_PARAMETER,
      string_value=self.to_json_string(legacy_config),
    )

    execution_role = iam.Role(
      self,
      'TaskExecutionRole',
      assumed_by=iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
      managed_policies=[
        iam.ManagedPolicy.from_aws_managed_policy_name(
          'service-role/AmazonECSTaskExecutionRolePolicy'
        ),
      ],
    )

    task_role = iam.Role(
      self,
      'TaskRole',
      assumed_by=iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
    )
    trails_table.grant_read_write_data(task_role)
    steps_table.grant_read_write_data(task_role)
    spillover_bucket.grant_read_write(task_role)
    legacy_parameter.grant_read(task_role)
    ssm.StringParameter.from_secure_string_parameter_attributes(
      self,
      'TrailsTokens',
      parameter_name=TOKENS_PARAMETER,
    ).grant_read(task_role)
    task_role.add_to_policy(
      iam.PolicyStatement(
        actions=['kms:Decrypt'],
        resources=[f'arn:aws:kms:{self.region}:{self.account}:alias/aws/ssm'],
      )
    )

    task_definition = ecs.FargateTaskDefinition(
      self,
      'TrailsTaskDef',
      cpu=2048,
      memory_limit_mib=4096,
      execution_role=execution_role,
      task_role=task_role,
    )

    task_definition.add_container(
      'trails-server',
      image=ecs.ContainerImage.from_ecr_repository(repository, digest),
      port_mappings=[ecs.PortMapping(container_port=CONTAINER_PORT)],
      environment={
        'HOST': '0.0.0.0',
        'PORT': str(CONTAINER_PORT),
        'IMAGE_DIGEST': digest,
      },
      logging=ecs.LogDriver.aws_logs(
        stream_prefix='trails',
        log_retention=logs.RetentionDays.TWO_WEEKS,
      ),
    )

    service = ecs.FargateService(
      self,
      'TrailsService',
      cluster=platform.cluster,
      task_definition=task_definition,
      # Two tasks keep mandatory recording available through one task or AZ loss.
      desired_count=2,
      assign_public_ip=True,
      vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
      service_name=config.service_name,
      circuit_breaker=ecs.DeploymentCircuitBreaker(enable=True, rollback=True),
    )
    service_resource = service.node.default_child
    assert isinstance(service_resource, ecs.CfnService)
    database = TrailsPostgres(self, 'TrailsPostgres', platform.vpc, service, _DATABASE)
    postgres = database.cluster
    postgres.grant_connect(task_role, _SERVER_ROLE).apply_before(service_resource)
    statements = DatabaseStatements(self, 'PostgresStatements', postgres, _DATABASE)
    bootstrap = statements.resource(
      self, 'PostgresRole', apply=(*bootstrap_statements(_SERVER_ROLE), 'SELECT 1')
    )
    search_extension = statements.resource(
      self, 'PostgresTrigram', apply=('CREATE EXTENSION IF NOT EXISTS pg_trgm',)
    )
    transition = statements.resource(
      self,
      'TransitionTables',
      apply=(
        *CREATE_TRANSITION,
        'GRANT SELECT, INSERT, UPDATE, DELETE ON public.transition, '
        f'public.transition_starts, public.transition_pointers TO "{_SERVER_ROLE}"',
      ),
      remove=DROP_TRANSITION,
    )
    transition.node.add_dependency(bootstrap)
    store_parameter = ssm.StringParameter(
      self,
      'TrailsPostgresStoreConfig',
      parameter_name=STORE_CONFIG_PARAMETER,
      string_value=self.to_json_string(
        {
          'backend': 'postgres',
          'connection': {
            'host': postgres.cluster_endpoint.hostname,
            'port': postgres.cluster_endpoint.port,
            'dbname': _DATABASE,
            'user': _SERVER_ROLE,
            'sslmode': 'verify-full',
          },
          'iam_region': self.region,
          'legacy': legacy_config,
        }
      ),
    )
    store_parameter.grant_read(task_role).apply_before(service_resource)
    service.node.add_dependency(legacy_parameter)
    service_resource.node.add_dependency(
      database.ingress, store_parameter, bootstrap, search_extension, transition
    )
    database.backup_selection.node.add_dependency(service_resource)

    target_group = elbv2.ApplicationTargetGroup(
      self,
      'TrailsTargetGroup',
      port=CONTAINER_PORT,
      protocol=elbv2.ApplicationProtocol.HTTP,
      targets=[service],
      vpc=platform.vpc,
      health_check=elbv2.HealthCheck(
        path='/health',
        healthy_http_codes='200',
        interval=Duration.seconds(30),
      ),
    )

    elbv2.ApplicationListenerRule(
      self,
      'TrailsListenerRule',
      listener=platform.https_listener,
      priority=30,
      conditions=[
        elbv2.ListenerCondition.host_headers(
          [f'trails.{infrastructure_config.delegated_subdomain}']
        ),
      ],
      target_groups=[target_group],
    )

    route53.ARecord(
      self,
      'TrailsDNSRecord',
      zone=platform.hosted_zone,
      record_name='trails',
      target=route53.RecordTarget.from_alias(targets.LoadBalancerTarget(platform.load_balancer)),
    )

    CfnOutput(
      self,
      'ServiceURL',
      value=f'https://trails.{infrastructure_config.delegated_subdomain}',
    )
