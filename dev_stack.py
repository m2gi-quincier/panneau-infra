"""An AWS Python Pulumi program"""

import json

import pulumi
from pulumi_aws import ec2, iam, s3, ssm

# Create an AWS resource (S3 Bucket)
bucket = s3.Bucket("my-bucket")

# Export the name of the bucket
pulumi.export("bucket_name", bucket.id)

s3.BucketObject("hello", bucket=bucket.id, key="hello.txt", content="Bonjour le monde")


# --- Docker VM -------------------------------------------------------------
# An EC2 instance (Amazon Linux 2023) with Docker installed at first boot.
# It has no inbound rules; use AWS Systems Manager Session Manager for shell
# access (no SSH keys or open ports required).
config = pulumi.Config()
instance_type = config.get("dockerVmInstanceType") or "t3.small"

# Use the account's default VPC and its subnets.
default_vpc = ec2.get_vpc(default=True)
default_subnets = ec2.get_subnets(
    filters=[ec2.GetSubnetsFilterArgs(name="vpc-id", values=[default_vpc.id])]
)

# Latest Amazon Linux 2023 AMI, resolved through the public SSM parameter.
al2023_ami = ssm.get_parameter(
    name="/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
)

# Egress-only security group.
docker_vm_sg = ec2.SecurityGroup(
    "docker-vm-sg",
    description="Docker VM: no inbound, all outbound",
    vpc_id=default_vpc.id,
    egress=[
        ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"]
        )
    ],
)

# IAM role so the instance can be managed through SSM Session Manager.
docker_vm_role = iam.Role(
    "docker-vm-role",
    assume_role_policy=json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "ec2.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
    ),
)
iam.RolePolicyAttachment(
    "docker-vm-ssm",
    role=docker_vm_role.name,
    policy_arn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
)
docker_vm_profile = iam.InstanceProfile("docker-vm-profile", role=docker_vm_role.name)

docker_user_data = """#!/bin/bash
set -euxo pipefail
dnf install -y docker
systemctl enable --now docker
usermod -aG docker ec2-user
"""

docker_vm = ec2.Instance(
    "docker-vm",
    ami=al2023_ami.value,
    instance_type=instance_type,
    subnet_id=default_subnets.ids[0],
    vpc_security_group_ids=[docker_vm_sg.id],
    iam_instance_profile=docker_vm_profile.name,
    user_data=docker_user_data,
    user_data_replace_on_change=True,
    metadata_options=ec2.InstanceMetadataOptionsArgs(
        http_tokens="required", http_endpoint="enabled"
    ),
    root_block_device=ec2.InstanceRootBlockDeviceArgs(
        volume_size=30, volume_type="gp3", encrypted=True
    ),
    tags={"Name": "docker-vm"},
)

pulumi.export("docker_vm_instance_id", docker_vm.id)
pulumi.export("docker_vm_private_ip", docker_vm.private_ip)
pulumi.export("docker_vm_public_ip", docker_vm.public_ip)
