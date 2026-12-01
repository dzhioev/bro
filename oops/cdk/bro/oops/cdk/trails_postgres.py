from typing import cast

from aws_cdk import (
  Duration,
  RemovalPolicy,
  aws_backup as backup,
  aws_ec2 as ec2,
  aws_events as events,
  aws_rds as rds,
  aws_secretsmanager as secretsmanager,
)
from constructs import Construct

_POSTGRES_PORT = 5432


class TrailsPostgres(Construct):
  def __init__(
    self,
    scope: Construct,
    construct_id: str,
    vpc: ec2.IVpc,
    service: ec2.IConnectable,
    database: str,
  ) -> None:
    super().__init__(scope, construct_id)
    subnets = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC)
    writer_subnet, reader_subnet = vpc.select_subnets(subnet_type=ec2.SubnetType.PUBLIC).subnets
    security_group = ec2.SecurityGroup(self, 'SecurityGroup', vpc=vpc)
    security_group.apply_removal_policy(RemovalPolicy.RETAIN)
    (service_group,) = service.connections.security_groups
    self.ingress = ec2.CfnSecurityGroupIngress(
      self,
      'ServiceIngress',
      group_id=security_group.security_group_id,
      source_security_group_id=service_group.security_group_id,
      ip_protocol='tcp',
      from_port=_POSTGRES_PORT,
      to_port=_POSTGRES_PORT,
    )
    engine = rds.DatabaseClusterEngine.aurora_postgres(
      version=rds.AuroraPostgresEngineVersion.VER_17_9,
    )
    parameters = rds.ParameterGroup(
      self, 'Parameters', engine=engine, parameters={'rds.force_ssl': '1'}
    )
    master = rds.DatabaseSecret(self, 'Master', username='trails_master')
    master.apply_removal_policy(RemovalPolicy.RETAIN)
    self.cluster = rds.DatabaseCluster(
      self,
      'Cluster',
      engine=engine,
      port=_POSTGRES_PORT,
      vpc=vpc,
      vpc_subnets=subnets,
      security_groups=[security_group],
      writer=rds.ClusterInstance.serverless_v2(
        'Writer', availability_zone=writer_subnet.availability_zone, publicly_accessible=False
      ),
      readers=[
        rds.ClusterInstance.serverless_v2(
          'Standby',
          availability_zone=reader_subnet.availability_zone,
          publicly_accessible=False,
          scale_with_writer=True,
        )
      ],
      serverless_v2_min_capacity=0.5,
      serverless_v2_max_capacity=4,
      storage_encrypted=True,
      iam_authentication=True,
      enable_data_api=True,
      deletion_protection=True,
      removal_policy=RemovalPolicy.RETAIN,
      credentials=rds.Credentials.from_secret(cast(secretsmanager.ISecret, master)),
      default_database_name=database,
      parameter_group=parameters,
      backup=rds.BackupProps(retention=Duration.days(7)),
    )
    (cluster_parameters,) = (
      child
      for child in parameters.node.children
      if isinstance(child, rds.CfnDBClusterParameterGroup)
    )
    cluster_parameters.apply_removal_policy(RemovalPolicy.RETAIN)
    assert self.cluster.secret is not None
    self.cluster.secret.apply_removal_policy(RemovalPolicy.RETAIN)

    vault = backup.BackupVault(
      self, 'BackupVault', removal_policy=RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE
    )
    plan = backup.BackupPlan(self, 'BackupPlan', backup_vault=vault)
    plan.add_rule(
      backup.BackupPlanRule(
        rule_name='Weekly',
        schedule_expression=events.Schedule.cron(minute='0', hour='3', week_day='SUN'),
        delete_after=Duration.days(90),
      )
    )
    plan.add_rule(
      backup.BackupPlanRule(
        rule_name='Monthly',
        schedule_expression=events.Schedule.cron(minute='0', hour='3', day='1'),
        delete_after=Duration.days(365),
      )
    )
    self.backup_selection = plan.add_selection(
      'Cluster', resources=[backup.BackupResource.from_rds_database_cluster(self.cluster)]
    )
