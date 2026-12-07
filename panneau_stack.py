"""E-commerce stack ("panneau").

Layout:
  * a private S3 bucket holding product images,
  * an internet-facing Application Load Balancer,
  * a frontend and a backend Auto Scaling Group behind the load balancer.
"""

import base64
import json

import pulumi
from pulumi_aws import autoscaling, ec2, iam, lb, s3

config = pulumi.Config()

frontend_port = config.get_int("frontendPort") or 80
backend_port = config.get_int("backendPort") or 8080
frontend_health_path = config.get("frontendHealthPath") or "/"
backend_health_path = config.get("backendHealthPath") or "/"
# ARN of an ACM certificate in this region. When set, the ALB terminates TLS on
# 443 and port 80 redirects to HTTPS. When unset, the ALB serves plain HTTP.
certificate_arn = config.get("certificateArn")

# --- Image bucket ------------------------------------------------------------
# Private bucket for product images. The backend reads/writes it through its
# instance role; browsers upload via presigned URLs (hence the CORS rule).
image_bucket = s3.Bucket("panneau-images", force_destroy=False)

image_bucket_public_access_block = s3.BucketPublicAccessBlock(
    "panneau-images-public-access-block",
    bucket=image_bucket.id,
    block_public_acls=True,
    block_public_policy=True,
    ignore_public_acls=True,
    restrict_public_buckets=True,
)

# Deny any request that does not use TLS (a Deny, so it grants no access).
# Applied after the public access block so the two do not race.
s3.BucketPolicy(
    "panneau-images-tls-only",
    bucket=image_bucket.id,
    policy=pulumi.Output.json_dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "DenyInsecureTransport",
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:*",
                    "Resource": [
                        image_bucket.arn,
                        pulumi.Output.concat(image_bucket.arn, "/*"),
                    ],
                    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                }
            ],
        }
    ),
    opts=pulumi.ResourceOptions(depends_on=[image_bucket_public_access_block]),
)

s3.BucketServerSideEncryptionConfiguration(
    "panneau-images-sse",
    bucket=image_bucket.id,
    rules=[
        s3.BucketServerSideEncryptionConfigurationRuleArgs(
            apply_server_side_encryption_by_default=s3.BucketServerSideEncryptionConfigurationRuleApplyServerSideEncryptionByDefaultArgs(
                sse_algorithm="AES256"
            )
        )
    ],
)

s3.BucketVersioning(
    "panneau-images-versioning",
    bucket=image_bucket.id,
    versioning_configuration=s3.BucketVersioningVersioningConfigurationArgs(
        status="Enabled"
    ),
)

pulumi.export("image_bucket_name", image_bucket.id)

# --- Network -----------------------------------------------------------------
# Use the account's default VPC and its subnets (one per AZ), like the dev stack.
default_vpc = ec2.get_vpc(default=True)
default_subnets = ec2.get_subnets(
    filters=[ec2.GetSubnetsFilterArgs(name="vpc-id", values=[default_vpc.id])]
)

# Load balancer: HTTP (and HTTPS when a certificate is configured) from the
# internet. The description is unchanged to avoid forcing a replacement.
alb_ingress = [
    ec2.SecurityGroupIngressArgs(
        protocol="tcp", from_port=80, to_port=80, cidr_blocks=["0.0.0.0/0"]
    )
]
if certificate_arn:
    alb_ingress.append(
        ec2.SecurityGroupIngressArgs(
            protocol="tcp", from_port=443, to_port=443, cidr_blocks=["0.0.0.0/0"]
        )
    )

alb_sg = ec2.SecurityGroup(
    "panneau-alb-sg",
    description="Panneau ALB: HTTP from the internet",
    vpc_id=default_vpc.id,
    ingress=alb_ingress,
    egress=[
        ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"]
        )
    ],
)

# Frontend instances: only reachable from the ALB.
frontend_sg = ec2.SecurityGroup(
    "panneau-frontend-sg",
    description="Panneau frontend: traffic from the ALB only",
    vpc_id=default_vpc.id,
    ingress=[
        ec2.SecurityGroupIngressArgs(
            protocol="tcp",
            from_port=frontend_port,
            to_port=frontend_port,
            security_groups=[alb_sg.id],
        )
    ],
    egress=[
        ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"]
        )
    ],
)

# Backend instances: only reachable from the ALB.
backend_sg = ec2.SecurityGroup(
    "panneau-backend-sg",
    description="Panneau backend: traffic from the ALB only",
    vpc_id=default_vpc.id,
    ingress=[
        ec2.SecurityGroupIngressArgs(
            protocol="tcp",
            from_port=backend_port,
            to_port=backend_port,
            security_groups=[alb_sg.id],
        )
    ],
    egress=[
        ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"]
        )
    ],
)

# --- Load balancer -----------------------------------------------------------
alb = lb.LoadBalancer(
    "panneau-alb",
    load_balancer_type="application",
    internal=False,
    security_groups=[alb_sg.id],
    subnets=default_subnets.ids,
    drop_invalid_header_fields=True,
)

frontend_tg = lb.TargetGroup(
    "panneau-frontend-tg",
    port=frontend_port,
    protocol="HTTP",
    vpc_id=default_vpc.id,
    target_type="instance",
    deregistration_delay=30,
    health_check=lb.TargetGroupHealthCheckArgs(
        path=frontend_health_path,
        matcher="200-399",
        interval=15,
        healthy_threshold=2,
        unhealthy_threshold=3,
    ),
)

backend_tg = lb.TargetGroup(
    "panneau-backend-tg",
    port=backend_port,
    protocol="HTTP",
    vpc_id=default_vpc.id,
    target_type="instance",
    deregistration_delay=30,
    health_check=lb.TargetGroupHealthCheckArgs(
        path=backend_health_path,
        matcher="200-399",
        interval=15,
        healthy_threshold=2,
        unhealthy_threshold=3,
    ),
)

# Default route goes to the frontend; /api/* goes to the backend.
if certificate_arn:
    # Port 80 only redirects to HTTPS; traffic is served by the 443 listener.
    http_listener = lb.Listener(
        "panneau-http",
        load_balancer_arn=alb.arn,
        port=80,
        protocol="HTTP",
        default_actions=[
            lb.ListenerDefaultActionArgs(
                type="redirect",
                redirect=lb.ListenerDefaultActionRedirectArgs(
                    port="443", protocol="HTTPS", status_code="HTTP_301"
                ),
            )
        ],
    )
    main_listener = lb.Listener(
        "panneau-https",
        load_balancer_arn=alb.arn,
        port=443,
        protocol="HTTPS",
        certificate_arn=certificate_arn,
        ssl_policy="ELBSecurityPolicy-TLS13-1-2-2021-06",
        default_actions=[
            lb.ListenerDefaultActionArgs(
                type="forward", target_group_arn=frontend_tg.arn
            )
        ],
    )
else:
    http_listener = lb.Listener(
        "panneau-http",
        load_balancer_arn=alb.arn,
        port=80,
        protocol="HTTP",
        default_actions=[
            lb.ListenerDefaultActionArgs(
                type="forward", target_group_arn=frontend_tg.arn
            )
        ],
    )
    main_listener = http_listener

api_rule = lb.ListenerRule(
    "panneau-api-rule",
    listener_arn=main_listener.arn,
    priority=10,
    actions=[
        lb.ListenerRuleActionArgs(type="forward", target_group_arn=backend_tg.arn)
    ],
    conditions=[
        lb.ListenerRuleConditionArgs(
            path_pattern=lb.ListenerRuleConditionPathPatternArgs(values=["/api/*"])
        )
    ],
)

pulumi.export(
    "website_url",
    pulumi.Output.concat("https://" if certificate_arn else "http://", alb.dns_name),
)

# Browsers upload images with presigned URLs, so the bucket needs CORS, but only
# for the site's own origin(s). Set `imageCorsAllowedOrigins` (a list) when the
# site is served from a custom domain; the default is the ALB's DNS name.
image_cors_origins: pulumi.Input[list[str]] = config.get_object(
    "imageCorsAllowedOrigins"
) or pulumi.Output.all(alb.dns_name).apply(
    lambda args: [f"http://{args[0]}", f"https://{args[0]}"]
)

s3.BucketCorsConfiguration(
    "panneau-images-cors",
    bucket=image_bucket.id,
    cors_rules=[
        s3.BucketCorsConfigurationCorsRuleArgs(
            allowed_methods=["GET", "PUT", "POST"],
            allowed_origins=image_cors_origins,
            allowed_headers=["*"],
            max_age_seconds=3000,
        )
    ],
)


# --- Compute: frontend and backend Auto Scaling Groups -----------------------
# Container images are config values. Defaults are placeholders: replace them
# with the real application images. Containers must listen on the tier port
# (the port is also passed to the container as the PORT env variable).
frontend_image = config.get("frontendImage") or "nginx:stable"
backend_image = config.get("backendImage") or "ealen/echo-server:latest"
# Target number of ALB requests per instance per minute before scaling out.
requests_per_instance = config.get_float("requestsPerInstance") or 500.0

# Latest Amazon Linux 2023 AMI, resolved by EC2 at launch time from the public
# SSM parameter (no AMI id baked into the template).
AL2023_AMI = (
    "resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
)

EC2_ASSUME_ROLE_POLICY = json.dumps(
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
)


def create_tier(
    name: str,
    *,
    image: str,
    port: int,
    security_group: ec2.SecurityGroup,
    target_group: lb.TargetGroup,
    instance_type: str,
    min_size: int,
    max_size: int,
    env: dict[str, pulumi.Input[str]] | None = None,
    extra_policy: pulumi.Input[str] | None = None,
) -> autoscaling.Group:
    """Create an auto-scaled, load-balanced container tier.

    Instances run one Docker container, are managed through SSM Session Manager
    (no SSH), and scale on CPU and on ALB requests per instance.
    """
    role = iam.Role(f"panneau-{name}-role", assume_role_policy=EC2_ASSUME_ROLE_POLICY)
    iam.RolePolicyAttachment(
        f"panneau-{name}-ssm",
        role=role.name,
        policy_arn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    )
    if extra_policy is not None:
        iam.RolePolicy(f"panneau-{name}-policy", role=role.id, policy=extra_policy)
    profile = iam.InstanceProfile(f"panneau-{name}-profile", role=role.name)

    env_flags = " ".join(f"-e {key}" for key in ["PORT", *(env or {}).keys()])

    def render_user_data(env_values: dict[str, str]) -> str:
        exports = "\n".join(f"export {k}='{v}'" for k, v in env_values.items())
        script = f"""#!/bin/bash
set -euxo pipefail
dnf install -y docker
systemctl enable --now docker
export PORT={port}
{exports}
docker run -d --restart always --name {name} -p {port}:{port} {env_flags} {image}
"""
        return base64.b64encode(script.encode()).decode()

    user_data = (
        pulumi.Output.all(**env).apply(lambda values: render_user_data(dict(values)))
        if env
        else pulumi.Output.from_input(render_user_data({}))
    )

    template = ec2.LaunchTemplate(
        f"panneau-{name}-lt",
        image_id=AL2023_AMI,
        instance_type=instance_type,
        iam_instance_profile=ec2.LaunchTemplateIamInstanceProfileArgs(
            name=profile.name
        ),
        user_data=user_data,
        update_default_version=True,
        network_interfaces=[
            ec2.LaunchTemplateNetworkInterfaceArgs(
                associate_public_ip_address="true",
                security_groups=[security_group.id],
            )
        ],
        metadata_options=ec2.LaunchTemplateMetadataOptionsArgs(
            http_tokens="required", http_endpoint="enabled"
        ),
        block_device_mappings=[
            ec2.LaunchTemplateBlockDeviceMappingArgs(
                device_name="/dev/xvda",
                ebs=ec2.LaunchTemplateBlockDeviceMappingEbsArgs(
                    volume_size=30, volume_type="gp3", encrypted="true"
                ),
            )
        ],
        tag_specifications=[
            ec2.LaunchTemplateTagSpecificationArgs(
                resource_type="instance", tags={"Name": f"panneau-{name}"}
            )
        ],
    )

    group = autoscaling.Group(
        f"panneau-{name}-asg",
        min_size=min_size,
        max_size=max_size,
        desired_capacity=min_size,
        vpc_zone_identifiers=default_subnets.ids,
        target_group_arns=[target_group.arn],
        health_check_type="ELB",
        health_check_grace_period=180,
        launch_template=autoscaling.GroupLaunchTemplateArgs(
            id=template.id, version=template.latest_version.apply(str)
        ),
        # Roll instances automatically when the launch template changes.
        instance_refresh=autoscaling.GroupInstanceRefreshArgs(
            strategy="Rolling",
            preferences=autoscaling.GroupInstanceRefreshPreferencesArgs(
                min_healthy_percentage=50
            ),
        ),
        tags=[
            autoscaling.GroupTagArgs(
                key="Name", value=f"panneau-{name}", propagate_at_launch=True
            )
        ],
        # A target group must be attached to a load balancer (via a listener
        # or listener rule) before an ASG can register instances with it;
        # otherwise AWS fails "Validating load balancer configuration".
        opts=pulumi.ResourceOptions(depends_on=[main_listener, api_rule]),
    )

    # Scale out/in to keep average CPU around 60%.
    autoscaling.Policy(
        f"panneau-{name}-cpu-scaling",
        autoscaling_group_name=group.name,
        policy_type="TargetTrackingScaling",
        target_tracking_configuration=autoscaling.PolicyTargetTrackingConfigurationArgs(
            predefined_metric_specification=autoscaling.PolicyTargetTrackingConfigurationPredefinedMetricSpecificationArgs(
                predefined_metric_type="ASGAverageCPUUtilization"
            ),
            target_value=60.0,
        ),
    )

    # Scale on traffic: keep ALB requests per instance around the target.
    autoscaling.Policy(
        f"panneau-{name}-request-scaling",
        autoscaling_group_name=group.name,
        policy_type="TargetTrackingScaling",
        target_tracking_configuration=autoscaling.PolicyTargetTrackingConfigurationArgs(
            predefined_metric_specification=autoscaling.PolicyTargetTrackingConfigurationPredefinedMetricSpecificationArgs(
                predefined_metric_type="ALBRequestCountPerTarget",
                resource_label=pulumi.Output.concat(
                    alb.arn_suffix, "/", target_group.arn_suffix
                ),
            ),
            target_value=requests_per_instance,
        ),
        # The target group must be attached to the ALB before this metric exists.
        opts=pulumi.ResourceOptions(depends_on=[main_listener, api_rule]),
    )

    return group


frontend_asg = create_tier(
    "frontend",
    image=frontend_image,
    port=frontend_port,
    security_group=frontend_sg,
    target_group=frontend_tg,
    instance_type=config.get("frontendInstanceType") or "t3.small",
    min_size=config.get_int("frontendMinSize") or 2,
    max_size=config.get_int("frontendMaxSize") or 10,
)

# The backend reads and writes product images in the bucket.
backend_asg = create_tier(
    "backend",
    image=backend_image,
    port=backend_port,
    security_group=backend_sg,
    target_group=backend_tg,
    instance_type=config.get("backendInstanceType") or "t3.small",
    min_size=config.get_int("backendMinSize") or 2,
    max_size=config.get_int("backendMaxSize") or 10,
    env={"IMAGE_BUCKET": image_bucket.id},
    extra_policy=image_bucket.arn.apply(
        lambda arn: json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                        "Resource": f"{arn}/*",
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:ListBucket"],
                        "Resource": arn,
                    },
                ],
            }
        )
    ),
)

pulumi.export("frontend_asg_name", frontend_asg.name)
pulumi.export("backend_asg_name", backend_asg.name)
