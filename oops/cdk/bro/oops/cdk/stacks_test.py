import json
from pathlib import Path
from unittest.mock import Mock, call

import aws_cdk as cdk
import pytest
from aws_cdk import assertions, aws_ec2 as ec2

from bro.base import credentials, host_config
from bro.oops.cdk import database_statements_handler
from bro.oops.cdk.app import create_app
from bro.oops.cdk.ecr import RepositoryStack
from bro.oops.cdk.image_build import ImageBuildStack
from bro.oops.cdk.platform import HostedZoneReference, PlatformStack
from bro.oops.cdk.trails import TrailsServerStack
from bro.oops.config import from_mapping, resolve
from bro.oops.postgres_bootstrap import bootstrap_statements

_ACCOUNT = '111111111111'
_DOMAIN = 'services.example.com'
_ZONE_ID = 'Z0123456789'
_DIGEST = 'sha256:' + '1' * 64


@pytest.mark.parametrize('directed', [False, True])
def test_infra_resolves_with_claude_defaults_without_the_harness(tmp_path, monkeypatch, directed):
  assert 'claude_code' not in credentials.default_registry()
  (tmp_path / 'creds').mkdir()
  (tmp_path / 'creds/infra+host.cred').write_text(json.dumps({'delegated_subdomain': _DOMAIN}))
  (tmp_path / 'creds/claude_code.cred').write_text('unused')
  (tmp_path / 'creds.json').write_text(json.dumps({'defaults': ['claude_code+', 'infra+host']}))
  host = tmp_path / 'host.json'
  host.write_text(json.dumps({'user': {'creds': ['claude_code+work']}}))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(tmp_path))
  monkeypatch.setattr(credentials, '_default_store', None)
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(host))
  if directed:
    monkeypatch.setenv('BRO_STORE', str(tmp_path))
  else:
    monkeypatch.delenv('BRO_STORE', raising=False)

  assert resolve().delegated_subdomain == _DOMAIN
  assert not credentials.available('claude_code')
  with pytest.raises(credentials.SecretNotFound):
    credentials.get('claude_code')


def _stacks(tmp_path):
  config = from_mapping({'delegated_subdomain': _DOMAIN})
  app = cdk.App(outdir=str(tmp_path / 'cdk.out'))
  environment = cdk.Environment(account=_ACCOUNT, region=config.region)
  platform = PlatformStack(
    app,
    config,
    hosted_zone=HostedZoneReference(hosted_zone_id=_ZONE_ID, zone_name=_DOMAIN),
    env=environment,
  )
  repository = RepositoryStack(app, config.repositories['trails'], env=environment)
  image_build = ImageBuildStack(app, config, env=environment)
  return app, platform, repository, image_build


def test_platform_stack_creates_the_shared_platform(tmp_path):
  _, stack, _, _ = _stacks(tmp_path)
  template = assertions.Template.from_stack(stack)

  assert stack.stack_name == 'BroPlatformStack'
  # pins the logical ids of a deployed platform: renaming a construct here
  # replaces the live VPC, cluster or load balancer on the next deploy
  assert set(template.to_json()['Resources']) == {
    'PlatformVpc423616FE',
    'PlatformVpcPublicSubnet1SubnetC0921B5D',
    'PlatformVpcPublicSubnet1RouteTable33B25D83',
    'PlatformVpcPublicSubnet1RouteTableAssociationDED98CD0',
    'PlatformVpcPublicSubnet1DefaultRouteD965B32B',
    'PlatformVpcPublicSubnet2Subnet0CB3B183',
    'PlatformVpcPublicSubnet2RouteTableDBBBB5C7',
    'PlatformVpcPublicSubnet2RouteTableAssociation756EF210',
    'PlatformVpcPublicSubnet2DefaultRouteA630D8A1',
    'PlatformVpcIGW237ABAED',
    'PlatformVpcVPCGW7B6F9C77',
    'PlatformClusterF99F789E',
    'WildcardCert4A8FDF87',
    'PlatformAlb03CABEBB',
    'PlatformAlbSecurityGroupDE8F554F',
    'PlatformAlbHttpsListener21F81026',
    'PlatformAlbHttpRedirectF29B7315',
  }
  template.has_resource_properties('AWS::ECS::Cluster', {'ClusterName': 'bro-services'})
  template.has_resource_properties(
    'AWS::CertificateManager::Certificate',
    {'DomainName': f'*.{_DOMAIN}', 'DomainValidationOptions': [{'DomainName': f'*.{_DOMAIN}'}]},
  )
  load_balancer_security_group = template.to_json()['Resources'][
    'PlatformAlbSecurityGroupDE8F554F'
  ]['Properties']
  assert load_balancer_security_group['SecurityGroupEgress'] == [
    {
      'CidrIp': '255.255.255.255/32',
      'Description': 'Disallow all traffic',
      'FromPort': 252,
      'IpProtocol': 'icmp',
      'ToPort': 86,
    }
  ]
  assert load_balancer_security_group['SecurityGroupIngress'] == [
    {
      'CidrIp': '0.0.0.0/0',
      'Description': 'Allow from anyone on port 443',
      'FromPort': 443,
      'IpProtocol': 'tcp',
      'ToPort': 443,
    },
    {
      'CidrIp': '0.0.0.0/0',
      'Description': 'Allow from anyone on port 80',
      'FromPort': 80,
      'IpProtocol': 'tcp',
      'ToPort': 80,
    },
  ]
  template.resource_count_is('AWS::ElasticLoadBalancingV2::Listener', 2)
  assert stack.handles.cluster is stack.cluster
  assert stack.handles.https_listener is stack.https_listener


def test_platform_stack_rejects_inline_load_balancer_egress(tmp_path):
  app, stack, _, _ = _stacks(tmp_path)
  stack.load_balancer.connections.allow_to(
    ec2.Peer.ipv4('10.0.0.0/8'),
    ec2.Port.tcp(8000),
    'Inline service egress',
  )

  with pytest.raises(
    RuntimeError,
    match=(
      'grant ALB-to-service permissions from each service stack as standalone security group '
      'rules, never inline on the platform security group'
    ),
  ):
    app.synth()


def test_repository_stack_preserves_repository_and_output_ids(tmp_path):
  _, _, stack, _ = _stacks(tmp_path)
  template = assertions.Template.from_stack(stack)

  assert stack.stack_name == 'BroTrailsECRStack'
  assert set(template.to_json()['Resources']) == {'TrailsServerRepo8F441D85'}
  assert set(template.to_json()['Outputs']) == {'ECRRepoURI'}
  template.has_resource_properties('AWS::ECR::Repository', {'RepositoryName': 'bro-trails-server'})


def _image_build_template(tmp_path, overrides):
  config = from_mapping({'delegated_subdomain': _DOMAIN, 'oops': {'image_build': overrides}})
  app = cdk.App(outdir=str(tmp_path / 'cdk.out'))
  stack = ImageBuildStack(
    app,
    config,
    env=cdk.Environment(account=_ACCOUNT, region=config.region),
  )
  return stack, assertions.Template.from_stack(stack)


def test_image_build_stack_is_parameterized_and_preserves_construct_ids(tmp_path):
  _, _, _, stack = _stacks(tmp_path)
  template = assertions.Template.from_stack(stack)

  assert stack.stack_name == 'BroImageBuildStack'
  assert set(template.to_json()['Resources']) == {
    'ImageBuildRoleAFF19194',
    'ImageBuildRoleDefaultPolicyBD902299',
    'ImageBuild30B7C98D',
  }
  template.has_resource_properties(
    'AWS::CodeBuild::Project',
    {
      'Name': 'bro-image-build',
      'Source': {
        'BuildSpec': 'oops/bro/oops/infra/buildspec.yml',
        'Location': 'https://github.com/example/deployment.git',
        'ReportBuildStatus': False,
        'Type': 'GITHUB',
      },
      'Environment': {
        'EnvironmentVariables': [
          {
            'Name': 'IMAGE_BUILD_SCRIPT',
            'Type': 'PLAINTEXT',
            'Value': 'oops/image_build.sh',
          }
        ]
      },
    },
  )


def test_image_build_stack_without_an_identity_grants_no_connection_access(tmp_path):
  _, template = _image_build_template(tmp_path, {})

  assert 'Auth' not in template.to_json()['Resources']['ImageBuild30B7C98D']['Properties']['Source']
  statements = template.to_json()['Resources']['ImageBuildRoleDefaultPolicyBD902299']['Properties'][
    'PolicyDocument'
  ]['Statement']
  assert all('codeconnections:GetConnection' not in s['Action'] for s in statements)


def test_image_build_stack_creates_the_named_connection_and_builds_as_it(tmp_path):
  _, template = _image_build_template(tmp_path, {'connection_name': 'bro-github'})

  resources = template.to_json()['Resources']
  assert 'GitHubSourceCredential' not in resources
  template.has_resource_properties(
    'AWS::CodeConnections::Connection',
    {'ConnectionName': 'bro-github', 'ProviderType': 'GitHub'},
  )
  source = resources['ImageBuild30B7C98D']['Properties']['Source']
  assert source['ReportBuildStatus'] is True
  assert source['Auth'] == {
    'Type': 'CODECONNECTIONS',
    'Resource': {'Fn::GetAtt': ['GitHubConnection', 'ConnectionArn']},
  }


def test_image_build_stack_builds_as_an_existing_connection(tmp_path):
  arn = 'arn:aws:codeconnections:us-east-1:111111111111:connection/abc'
  _, template = _image_build_template(tmp_path, {'connection_arn': arn})

  resources = template.to_json()['Resources']
  assert 'GitHubConnection' not in resources
  assert resources['ImageBuild30B7C98D']['Properties']['Source']['Auth'] == {
    'Type': 'CODECONNECTIONS',
    'Resource': arn,
  }
  access = resources['ConnectionAccessE5344D3B']
  assert arn in str(access['Properties']['PolicyDocument']['Statement'])
  assert resources['ImageBuild30B7C98D']['DependsOn'] == ['ConnectionAccessE5344D3B']


@pytest.fixture
def trails_stack(tmp_path):
  config = from_mapping({'delegated_subdomain': _DOMAIN})
  app = cdk.App(outdir=str(tmp_path / 'cdk.out'))
  return TrailsServerStack(
    app,
    config,
    image_digest=_DIGEST,
    env=cdk.Environment(account=_ACCOUNT, region=config.region),
  )


def test_trails_stack_preserves_service_resources_without_legacy_storage(trails_stack):
  template = assertions.Template.from_stack(trails_stack)

  assert trails_stack.stack_name == 'BroTrailsServerStack'
  assert {
    'PlatformLoadBalancerSecurityGrouptoBroTrailsServerStackTrailsServiceSecurityGroup1A4A1C358004D5F2728C',
    'TaskExecutionRole250D2532',
    'TaskExecutionRoleDefaultPolicyA84DD1B0',
    'TaskRole30FC0FBB',
    'TaskRoleDefaultPolicy07FC53DE',
    'TrailsDNSRecordDF0E7F5D',
    'TrailsListenerRule6DB69EDC',
    'TrailsService6D10D106',
    'TrailsServiceSecurityGroup58DDDDEE',
    'TrailsServiceSecurityGroupfromBroTrailsServerStackPlatformLoadBalancerSecurityGroupC26F5B8680041A4A149B',
    'TrailsTargetGroup3CD82A7D',
    'TrailsTaskDef58071EE2',
    'TrailsTaskDeftrailsserverLogGroupCDFF4313',
  } <= set(template.to_json()['Resources'])
  template.resource_count_is('AWS::DynamoDB::Table', 0)
  template.resource_count_is('AWS::S3::Bucket', 0)
  template.has_resource_properties(
    'AWS::ECS::Service', {'ServiceName': 'trails-server', 'DesiredCount': 2}
  )
  template.has_resource_properties('AWS::ElasticLoadBalancingV2::ListenerRule', {'Priority': 30})
  template.has_resource_properties('AWS::Route53::RecordSet', {'Name': f'trails.{_DOMAIN}.'})
  assert set(template.to_json()['Outputs']) == {'ServiceURL'}


def _only_resource(template, type_name):
  ((name, resource),) = template.find_resources(type_name).items()
  return name, resource


def test_postgres_cluster_and_backup_are_retained(trails_stack):
  template = assertions.Template.from_stack(trails_stack)
  cluster_id, cluster = _only_resource(template, 'AWS::RDS::DBCluster')
  properties = cluster['Properties']
  assert cluster['DeletionPolicy'] == cluster['UpdateReplacePolicy'] == 'Retain'
  assert properties['Engine'] == 'aurora-postgresql'
  assert properties['EngineVersion'].split('.')[0] == '17'
  assert properties['BackupRetentionPeriod'] == 7
  assert properties['DeletionProtection'] is True
  assert properties['StorageEncrypted'] is True
  assert properties['EnableIAMDatabaseAuthentication'] is True
  assert properties['EnableHttpEndpoint'] is True

  instances = list(template.find_resources('AWS::RDS::DBInstance').values())
  assert len(instances) == 2
  assert len({instance['Properties']['AvailabilityZone'] for instance in instances}) == 2
  for instance in instances:
    assert instance['Properties']['DBClusterIdentifier'] == {'Ref': cluster_id}
    assert instance['Properties']['DBInstanceClass'] == 'db.serverless'
    assert instance['Properties']['PubliclyAccessible'] is False
  assert {instance['Properties']['PromotionTier'] for instance in instances} == {0, 1}
  assert properties['ServerlessV2ScalingConfiguration'] == {'MinCapacity': 0.5, 'MaxCapacity': 4}
  template.has_resource_properties(
    'AWS::RDS::DBClusterParameterGroup', {'Parameters': {'rds.force_ssl': '1'}}
  )

  service_id, service = _only_resource(template, 'AWS::ECS::Service')
  network = service['Properties']['NetworkConfiguration']['AwsvpcConfiguration']
  _, subnet_group = _only_resource(template, 'AWS::RDS::DBSubnetGroup')
  assert subnet_group['Properties']['SubnetIds'] == network['Subnets']
  assert len(network['Subnets']) == 2
  [database_group] = properties['VpcSecurityGroupIds']
  [service_group] = network['SecurityGroups']
  assert (
    'SecurityGroupIngress'
    not in template.to_json()['Resources'][database_group['Fn::GetAtt'][0]]['Properties']
  )
  [(ingress, rule)] = [
    (name, rule)
    for name, rule in template.find_resources('AWS::EC2::SecurityGroupIngress').items()
    if rule['Properties']['GroupId'] == database_group
  ]
  assert rule['Properties']['SourceSecurityGroupId'] == service_group
  assert (
    rule['Properties']['FromPort'] == rule['Properties']['ToPort'] == properties['Port'] == 5432
  )
  assert rule['Properties']['IpProtocol'] == 'tcp'
  assert ingress in service['DependsOn']

  vault_id, vault = _only_resource(template, 'AWS::Backup::BackupVault')
  assert vault['DeletionPolicy'] == 'RetainExceptOnCreate'
  assert vault['UpdateReplacePolicy'] == 'Retain'
  plan_id, plan = _only_resource(template, 'AWS::Backup::BackupPlan')
  rules = plan['Properties']['BackupPlan']['BackupPlanRule']
  assert {rule['ScheduleExpression']: rule['Lifecycle']['DeleteAfterDays'] for rule in rules} == {
    'cron(0 3 ? * SUN *)': 90,
    'cron(0 3 1 * ? *)': 365,
  }
  assert all(
    rule['TargetBackupVault'] == {'Fn::GetAtt': [vault_id, 'BackupVaultName']} for rule in rules
  )
  _, selection = _only_resource(template, 'AWS::Backup::BackupSelection')
  assert service_id in selection['DependsOn']
  assert selection['Properties']['BackupPlanId'] == {'Fn::GetAtt': [plan_id, 'BackupPlanId']}
  assert selection['Properties']['BackupSelection']['Resources'] == [
    template.to_json()['Resources']['PostgresRole']['Properties']['ClusterArn']
  ]


def test_postgres_config_and_database_login_reach_the_service(trails_stack):
  template = assertions.Template.from_stack(trails_stack)
  cluster_id, cluster = _only_resource(template, 'AWS::RDS::DBCluster')
  store_id, parameter = _only_resource(template, 'AWS::SSM::Parameter')
  assert parameter['Properties']['Name'] == '/trails/postgres-store-config'
  separator, parts = parameter['Properties']['Value']['Fn::Join']
  values = {
    json.dumps({'Fn::GetAtt': [cluster_id, 'Endpoint.Address']}): 'writer.example.net',
    json.dumps({'Fn::GetAtt': [cluster_id, 'Endpoint.Port']}): str(cluster['Properties']['Port']),
  }
  store = json.loads(
    separator.join(part if isinstance(part, str) else values[json.dumps(part)] for part in parts)
  )
  assert 'legacy' not in store
  assert store['backend'] == 'postgres'
  assert store['iam_region'] == trails_stack.region
  connection = store['connection']
  assert connection == {
    'host': 'writer.example.net',
    'port': cluster['Properties']['Port'],
    'dbname': cluster['Properties']['DatabaseName'],
    'user': 'trails_server',
    'sslmode': 'verify-full',
  }
  policies = template.to_json()['Resources']['TaskRoleDefaultPolicy07FC53DE']['Properties'][
    'PolicyDocument'
  ]['Statement']
  [connect] = [policy for policy in policies if policy['Action'] == 'rds-db:connect']
  assert {'Fn::GetAtt': [cluster_id, 'DBClusterResourceId']} in connect['Resource']['Fn::Join'][1]
  assert connect['Resource']['Fn::Join'][1][-1] == f'/{connection["user"]}'
  for policy in policies:
    actions = policy['Action']
    if isinstance(actions, str):
      actions = [actions]
    assert not any(action.startswith(('dynamodb:', 's3:', 'secretsmanager:')) for action in actions)
    assert 'parameter/trails/store-config' not in json.dumps(policy['Resource'])
  _, service = _only_resource(template, 'AWS::ECS::Service')
  assert {store_id, 'PostgresRole'} <= set(service['DependsOn'])


def test_stack_bootstraps_the_server_role_with_the_master(trails_stack, monkeypatch):
  template = assertions.Template.from_stack(trails_stack)
  name, bootstrap = _only_resource(template, 'Custom::DatabaseStatements')
  assert name == 'PostgresRole'
  assert set(template.find_resources('AWS::RDS::DBInstance')) <= set(bootstrap['DependsOn'])
  secret_id, secret = _only_resource(template, 'AWS::SecretsManager::Secret')
  assert secret['Properties']['GenerateSecretString']['GenerateStringKey'] == 'password'
  attachment_id, attachment = _only_resource(
    template, 'AWS::SecretsManager::SecretTargetAttachment'
  )
  assert attachment['Properties']['SecretId'] == {'Ref': secret_id}
  assert bootstrap['Properties']['SecretArn'] == {'Ref': attachment_id}
  template.has_resource_properties(
    'AWS::Lambda::Function',
    {
      'Handler': 'index.handle',
      'Code': {
        'ZipFile': Path(database_statements_handler.__file__).read_text(),
      },
    },
  )
  apply = bootstrap['Properties']['Apply']
  assert tuple(apply[:-1]) == bootstrap_statements('trails_server')
  assert apply[-1] == 'SELECT 1'
  assert bootstrap['Properties']['Remove'] == []

  data_api = Mock()
  client = Mock(return_value=data_api)
  monkeypatch.setattr(database_statements_handler.boto3, 'client', client)
  properties = {**bootstrap['Properties'], 'ClusterArn': 'cluster-arn', 'SecretArn': 'master-arn'}
  event = {'StackId': 'stack', 'LogicalResourceId': name, 'ResourceProperties': properties}
  initial = database_statements_handler.handle({**event, 'RequestType': 'Create'}, None)
  assert initial['PhysicalResourceId']
  for request in ('Create', 'Update', 'Delete'):
    data_api.reset_mock()
    result = database_statements_handler.handle({**event, 'RequestType': request, **initial}, None)
    assert result == initial
    assert data_api.execute_statement.call_args_list == [
      call(
        resourceArn='cluster-arn',
        secretArn='master-arn',
        database=properties['Database'],
        sql=statement,
      )
      for statement in properties['Remove' if request == 'Delete' else 'Apply']
    ]
  assert client.call_args_list and all(
    request == call('rds-data') for request in client.call_args_list
  )


def test_database_statements_provider_executes_removals_from_the_delete_event(monkeypatch):
  data_api = Mock()
  monkeypatch.setattr(database_statements_handler.boto3, 'client', Mock(return_value=data_api))
  event = {
    'RequestType': 'Delete',
    'PhysicalResourceId': 'existing-resource',
    'ResourceProperties': {
      'ClusterArn': 'cluster-arn',
      'SecretArn': 'master-arn',
      'Database': 'database',
      'Apply': ['CREATE TABLE example (id int)'],
      'Remove': ['DROP TABLE example'],
    },
  }

  assert database_statements_handler.handle(event, None) == {
    'PhysicalResourceId': 'existing-resource'
  }
  data_api.execute_statement.assert_called_once_with(
    resourceArn='cluster-arn', secretArn='master-arn', database='database', sql='DROP TABLE example'
  )


def test_repository_app_carries_only_its_own_stacks(tmp_path):
  config = from_mapping({'delegated_subdomain': _DOMAIN})
  app = cdk.App(outdir=str(tmp_path / 'cdk.out'))

  application, stacks = create_app(config, _ACCOUNT, app=app, image_digest=_DIGEST)

  assembly = application.synth()

  assert {artifact.stack_name for artifact in assembly.stacks} == {
    'BroTrailsECRStack',
    'BroImageBuildStack',
    'BroTrailsServerStack',
  }
  assert set(stacks.trails.dependencies) == {stacks.repository}
  trails = json.dumps(assertions.Template.from_stack(stacks.trails).to_json())
  assert 'Fn::ImportValue' not in trails
