import boto3


def handle(event, _context):
  request = event['RequestType']
  properties = event['ResourceProperties']
  if request == 'Create':
    physical_id = f'{event["StackId"]}/{event["LogicalResourceId"]}'
  else:
    physical_id = event['PhysicalResourceId']

  if request in ('Create', 'Update'):
    statements = properties['Apply']
  elif request == 'Delete':
    statements = properties['Remove']
  else:
    raise ValueError(f'unsupported request type: {request}')

  if statements:
    data = boto3.client('rds-data')
    for statement in statements:
      data.execute_statement(
        resourceArn=properties['ClusterArn'],
        secretArn=properties['SecretArn'],
        database=properties['Database'],
        sql=statement,
      )
  return {'PhysicalResourceId': physical_id}
