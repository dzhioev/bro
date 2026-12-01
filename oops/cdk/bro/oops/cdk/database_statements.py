from collections.abc import Sequence
from pathlib import Path
from typing import cast

from aws_cdk import (
  CustomResource,
  Duration,
  aws_iam as iam,
  aws_lambda as lambda_,
  aws_rds as rds,
  custom_resources,
)
from constructs import Construct


class DatabaseStatements(Construct):
  def __init__(
    self, scope: Construct, construct_id: str, cluster: rds.DatabaseCluster, database: str
  ) -> None:
    super().__init__(scope, construct_id)
    secret = cluster.secret
    if secret is None:
      raise ValueError('the Data API requires a cluster secret')
    self._cluster = cluster
    self._database = database
    self._secret_arn = secret.secret_arn
    handler = lambda_.Function(
      self,
      'Handler',
      runtime=lambda_.Runtime.PYTHON_3_13,
      handler='index.handle',
      timeout=Duration.minutes(3),
      code=lambda_.Code.from_inline(
        Path(__file__).with_name('database_statements_handler.py').read_text()
      ),
    )
    self._sql_grant = iam.Grant.add_to_principal(
      grantee=handler,
      actions=['rds-data:ExecuteStatement'],
      resource_arns=[cluster.cluster_arn],
    )
    self._secret_grant = secret.grant_read(handler)
    self._provider = custom_resources.Provider(
      self, 'Provider', on_event_handler=cast(lambda_.IFunction, handler)
    )

  def resource(
    self,
    scope: Construct,
    construct_id: str,
    *,
    apply: Sequence[str],
    remove: Sequence[str] = (),
  ) -> CustomResource:
    resource = CustomResource(
      scope,
      construct_id,
      resource_type='Custom::DatabaseStatements',
      service_token=self._provider.service_token,
      properties={
        'ClusterArn': self._cluster.cluster_arn,
        'SecretArn': self._secret_arn,
        'Database': self._database,
        'Apply': list(apply),
        'Remove': list(remove),
      },
    )
    resource.node.add_dependency(self._cluster)
    resource.node.add_dependency(self._provider)
    self._sql_grant.apply_before(resource)
    self._secret_grant.apply_before(resource)
    return resource
