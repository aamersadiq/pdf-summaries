# AWS deployment

Two ways to run the app on AWS, which AWS resources each one uses, what they replace from the local setup, and what they cost.

**Status: proposal, for the user to approve.** Nothing here has been created in AWS, and the app has not yet run there. How the app is built today is in [ARCHITECTURE.md](ARCHITECTURE.md).

Last updated: 2026-12-27

**Choices option 2 assumes** (section 9 lists the ones that need your decision):
- Region: Sydney (`ap-southeast-2`).
- Containers run on **ECS Fargate**, AWS's service for running containers without looking after servers.
- Everything is described in **Terraform** (infrastructure written as code), so one command can create it and one can remove it.

## The two options

| | Option 1: one server | Option 2: managed AWS services |
|---|---|---|
| **In short** | One rented Linux computer (EC2) runs today's Docker Compose setup | Each part runs on its own AWS service |
| **Cost a month, before Claude usage** | **about US$143** | **about US$480 to 610** |
| **Cost a year** | about US$1,700 | about US$5,700 to 7,300 |
| **Work before it runs** | Little | More: Terraform, and testing with S3 |
| **If something breaks** | Everything stops until someone fixes it | AWS restarts containers and backs up the database |
| **Who looks after it** | You: updates, backups, security | Mostly AWS |
| **Supported by Langfuse for real use** | **No**: its Compose setup is for local use and single test machines | Yes, with ClickHouse Cloud |
| **Good for** | A trial | Real use, with a website depending on it |

**Option 1 is cheaper**, by about US$335 to US$470 a month. Claude usage costs the same in both. The price difference pays for backups, recovery and less upkeep, so option 2 is the recommendation for real use.

### Option 1: the resources

| Resource | Size | US$ a month |
|---|---|---:|
| EC2 server, `t4g.xlarge` | 4 processors, 16 GB of memory, always on | 124 |
| Disk (EBS gp3) | 100 GB: PDFs, databases and traces | 10 |
| Daily disk backups (EBS snapshots) | Up to about 100 GB | 5 |
| Public IP address | 1 | 4 |
| Security group, IAM role | No open ports; administrators connect with AWS Session Manager | 0 |
| **Total** | | **143** |

- **To pay less:** switch the server off when it is not needed. The server part is charged only while it runs, so at 50 hours a week the total falls to about US$56 a month.
- **Not tested yet:** `t4g` servers have ARM processors. Langfuse, ClickHouse, PostgreSQL, Redis and MinIO all publish ARM versions, but our own image has not been built for ARM. If that fails, `t3a.xlarge` (Intel/AMD type) costs about US$15 more.
- **PDFs** are copied into the server's `input/` folder. There is no S3 bucket.
- **Ollama is switched off.** Summaries come from Claude, as in option 2.

**The rest of this document describes option 2**, except where it says otherwise.

## 1. The short list

| What | AWS service | Used for |
|---|---|---|
| PDF files | **S3**, mounted as a folder with **S3 Files** | `input/`, `processed/`, `failed/` |
| Database | **RDS for PostgreSQL 16** | The app's records and summaries; Langfuse's own settings |
| App and Langfuse containers | **ECS on Fargate** | The worker, Langfuse web, Langfuse worker, and jobs that run once |
| Container images | **ECR** | Stores the app's Docker image |
| Langfuse queue | **ElastiCache (Valkey)** | Replaces the local Redis |
| Langfuse trace store | **ClickHouse Cloud** (bought through AWS Marketplace), or ClickHouse on EC2 | AWS has no ClickHouse service of its own |
| Langfuse files | **S3** (a second bucket) | Replaces the local MinIO |
| Passwords and keys | **Secrets Manager** and **KMS** | Replaces `.env` for secrets |
| Web access for reviewers | **Application Load Balancer**, **ACM**, **Route 53** | The Langfuse page over HTTPS |
| Private network | **VPC**, subnets, **NAT gateway**, security groups | Keeps the database and workers off the internet |
| Logs and alerts | **CloudWatch** and **SNS** | Logs, alarms, emails |
| Permissions | **IAM** | Each part may do only its own job |
| Summaries | **Claude API** (outside AWS) | Reached over the internet, as in the current design |

## 2. The picture

![AWS deployment](../build_docs/diagrams/aws-deployment.drawio.svg)

**How to read the diagram.** Solid boxes run all the time. Dashed boxes run once and stop. The number on each arrow matches a line here.

1. The **upstream process** uploads a PDF to the `input/` folder of the PDF bucket.
2. **S3 Files** shows the bucket as an ordinary folder and keeps the two in step.
3. The **pdfsum worker** reads PDFs from that folder and moves each one to `processed/` or `failed/`.
4. The worker keeps its records and the summaries in **RDS PostgreSQL**.
5. The worker sends the PDF to the **Claude API** through the NAT gateway, the private network's way out to the internet.
6. Langfuse keeps its traces in **ClickHouse Cloud**, by the same way out.
7. A **reviewer** opens Langfuse through the load balancer, over HTTPS.
8. The worker sends traces to **Langfuse web** and reads the reviewers' decisions back.
9. Langfuse web uses the same RDS server, in a database of its own.
10. The Langfuse containers pass work to each other through **ElastiCache**.
11. **GitHub Actions** (or an operator) builds the app's image and puts it in **ECR**.

ECR, Secrets Manager, CloudWatch and the Langfuse bucket serve several containers, so their arrows are left out.

## 3. What replaces what

| Local (Docker Compose) | On AWS |
|---|---|
| `worker` | ECS service `pdfsum-worker`, always exactly 1 copy |
| `migrate` | One-off ECS task, run at each release before the worker is updated |
| `langfuse-setup` | One-off ECS task, run after Langfuse starts for the first time |
| `eval` | One-off ECS task, started by hand (it costs money) |
| `init` | Not needed: Terraform creates the secrets |
| `ollama`, `ollama-init` | **Not deployed.** Production uses Claude |
| `postgres` and `langfuse-postgres` | One RDS server with two databases, each with its own user |
| `langfuse-web`, `langfuse-worker` | Two ECS services |
| `clickhouse` | ClickHouse Cloud, or one EC2 server |
| `redis` | ElastiCache for Valkey |
| `minio` | S3 bucket |
| `data/` folder | S3 bucket mounted with S3 Files |
| `.env` | Secrets Manager for secrets; the ECS task definition for ordinary settings |

## 4. The deployment units in detail

### 4.1 Containers (ECS on Fargate)

| Unit | Image | Starting size | Copies | Notes |
|---|---|---|---|---|
| `pdfsum-worker` | Ours, from ECR | 1 vCPU, 2 GB | **1** | Uses about 220 MB when idle on the local machine. Health check: `pdfsum healthcheck` |
| `langfuse-web` | Langfuse 4.101.0 | 2 vCPU, 4 GB | 1 | Langfuse's stated minimum. Use 2 copies if reviews must survive a failure |
| `langfuse-worker` | Langfuse 4.101.0 | 2 vCPU, 4 GB | 1 | Langfuse's stated minimum |
| `pdfsum-migrate` | Ours | 0.25 vCPU, 0.5 GB | Run once per release | `alembic upgrade head` |
| `pdfsum-langfuse-setup` | Ours | 0.25 vCPU, 0.5 GB | Run once | `pdfsum langfuse setup` |
| `pdfsum-eval` | Ours | 1 vCPU, 2 GB | By hand | `pdfsum eval run`. Each run costs a few US dollars in Claude calls |

Two settings matter for the worker:
- **One copy only.** At a release, the old worker stops before the new one starts (ECS: minimum healthy 0%, maximum 100%). PDFs wait in `input/` meanwhile.
- **Stop time 120 seconds.** The worker needs that long to finish or hand back a document. It is also the most Fargate allows, so `STOP_GRACE_SECONDS` cannot be raised above its 90 seconds.

An operator runs commands such as `pdfsum status` with ECS Exec, which opens a session inside the running container. No SSH server is needed.

### 4.2 Files (S3)

| Bucket | Holds | Settings |
|---|---|---|
| PDFs | `input/`, `processed/`, `failed/` | Versioning on (S3 Files needs it); old versions deleted after 90 days |
| Langfuse | Trace events, media, exports | Read by the Langfuse containers only |
| Test set | The evaluation PDFs | Used only by `pdfsum-eval` |
| Terraform state | The record of what Terraform created | Versioning on; administrators only |

All buckets: public access blocked, encrypted, HTTPS only.

**Why S3 Files.** The app reads and moves ordinary files. S3 Files mounts a bucket as a folder, so the code should not need rewriting, and the upstream process can simply upload to S3. Things to know:
- **It has no hard links** (two names for one file). The app normally uses one to move a file safely, and already falls back to a checked copy where links are refused. This must be tested on real S3 Files before go-live.
- **Changes reach the bucket after about a minute.** A PDF the worker has moved appears in `processed/` with that delay. The worker itself sees it at once.
- **The bucket wins a conflict.** If someone uploads a new file over one the worker is moving, S3 Files puts the worker's version in a "lost and found" folder. The upstream process should never reuse a filename, and an alarm should watch that folder.

**Fallback:** if that test fails, use **EFS** (AWS's shared folder service). It supports hard links, but uploads would then need a small extra step to reach it.

### 4.3 Database (RDS for PostgreSQL)

| Setting | Value |
|---|---|
| Version | PostgreSQL 16 (the app needs 16 or later; Langfuse recommends 16) |
| Size | `db.t4g.medium` (2 vCPU, 4 GB, Langfuse's stated minimum), 50 GB disk |
| Databases | `pdfsum` and `langfuse`, each with its own user |
| Backups | Automatic, kept 14 days, restorable to any minute in that time |
| Protection | Encrypted, not reachable from the internet, deletion protection on |
| Second copy in another data centre (Multi-AZ) | Off at first; turn it on when the website starts reading from the database |

This is the most important store: it holds every summary and is the source of truth for review decisions.

### 4.4 Langfuse's other stores

- **ElastiCache for Valkey:** one `cache.t4g.small`, with `maxmemory-policy=noeviction` so queued work is never dropped. It has slightly less memory (1.37 GB) than Langfuse's general guide (1.5 GB), but it is the default in Langfuse's own AWS module.
- **ClickHouse:** holds the traces. If it is lost, the traces are lost, but no summary or review decision is. The two ways to run it are compared in section 9.

### 4.5 Network

| Resource | Purpose |
|---|---|
| VPC across 2 data centres (availability zones) | The private network |
| Public subnets | The load balancer and the NAT gateway only |
| Private subnets | All containers, the database, the cache and the S3 Files connection |
| NAT gateway (1) | The way out to the Claude API and ClickHouse Cloud. Nothing can come in through it |
| S3 gateway endpoint | Direct, free route to S3 |
| Application Load Balancer | HTTPS for Langfuse; open only to the reviewers' addresses |
| ACM certificate and Route 53 record | The web address, such as `langfuse.<your-domain>` |
| ECS Service Connect | Lets the worker reach Langfuse privately, without the load balancer |
| Security groups | Firewall rules: only the containers may reach the database and the cache |

### 4.6 Secrets (Secrets Manager)

| Secret | Used by |
|---|---|
| Claude API key (you enter it yourself) | Worker, eval |
| App database address, with its password | Worker, migrate, eval |
| Langfuse public and secret key | Worker, setup, eval, Langfuse web |
| Langfuse database address, `NEXTAUTH_SECRET`, `SALT`, `ENCRYPTION_KEY` | Langfuse containers |
| ClickHouse password, Valkey password | Langfuse containers |
| Langfuse first admin password | Langfuse web |

One KMS key encrypts them. ECS passes each secret to a container as an environment variable, which is how the app already reads them.

### 4.7 Permissions (IAM)

| Role | May do |
|---|---|
| Worker | Read and write the PDF folder. Nothing else in AWS |
| Eval | Read and write the test set bucket |
| Langfuse | Read and write the Langfuse bucket |
| ECS start-up role | Fetch images and secrets, write logs |
| Upstream process | Add files to `input/` only |
| GitHub Actions | Push images and start a release, with short-lived access and no stored AWS key |

### 4.8 Logs and alarms (CloudWatch and SNS)

The app already writes its logs as JSON, which CloudWatch can search and count. Logs are kept 30 days. These alarms send an email through SNS:

| Alarm | Meaning |
|---|---|
| Worker not running or unhealthy for 10 minutes | PDFs are not being processed |
| A document failed | Someone should look in `failed/` |
| Worker waiting for the model provider | Claude is down, or the key or credit has a problem |
| Files in the S3 Files "lost and found" folder | A filename was reused |
| Database disk nearly full, or CPU high | RDS needs attention |
| Langfuse web unhealthy | Reviews cannot be done; summaries still are |
| Monthly AWS spend above a limit (AWS Budgets) | Unexpected cost |

## 5. How a release works

1. GitHub Actions runs the tests, builds the image and pushes it to ECR.
2. The `pdfsum-migrate` task updates the database.
3. ECS stops the old worker, waiting up to 120 seconds, and starts the new one.
4. The health check passes, or ECS goes back to the previous version.

A change to a prompt or a model must also pass `pdfsum eval run` first, as today.

## 6. Backups and recovery

| Store | Backup | If it is lost |
|---|---|---|
| RDS | Automatic, 14 days | Restore; at most a few minutes of work is repeated |
| PDF bucket | Versioning | Recover the earlier version |
| ClickHouse | ClickHouse Cloud's own backups, or daily disk snapshots on EC2 | Trace history is lost, summaries are not |
| ElastiCache | None | Some queued traces are lost |
| Everything else | Terraform and ECR | Create it again |

A restore should be tested once before go-live.

## 7. Estimated cost

US dollars a month, before tax, running all the time. Prices are AWS's list prices for Sydney on 2026-12-26, for 730 hours.

| Item | US$ a month |
|---|---:|
| ECS: `pdfsum-worker` | 43 |
| ECS: Langfuse web and worker | 173 |
| RDS `db.t4g.medium`, one data centre, 50 GB | 81 |
| ElastiCache `cache.t4g.small` | 28 |
| Load balancer | 24 |
| NAT gateway | 43 |
| Public IP addresses (3) | 11 |
| Secrets, encryption key, alarms | 6 |
| **Total without ClickHouse** | **about 410** |
| ClickHouse on EC2 (`t4g.large`, 50 GB) | 67 |
| *or* ClickHouse Cloud, Basic plan, 8 GB, always on | up to 200 |
| **Total** | **about 480 to 610** |

- **Not included:** Claude usage, storage and traffic (small at this volume), logs, a domain name, and a second (test) environment.
- **A second database copy** (Multi-AZ) adds about US$81.
- **Most of this is Langfuse.** Its containers, cache, load balancer and trace store make up roughly US$290 to US$430 of the total.

Option 1, one server, costs about US$143 a month. See "The two options" at the top.

## 8. Work needed before go-live

| # | Work | Why |
|---|---|---|
| 1 | Write the Terraform | Creates everything above |
| 2 | Test the worker on real S3 Files: moves, restarts, reused names | No hard links there; no PDF may be lost |
| 3 | Connect to RDS over an encrypted, verified connection | The local database does not use one |
| 4 | Build and test on Linux in GitHub Actions | The repo has no automated build yet |
| 5 | Add the alarms | Nobody is watching the logs |
| 6 | Set `LLM_PROVIDER=anthropic`, set the app's own limits (`LIVE_DAILY_LIMIT_USD`, `LIVE_MONTHLY_LIMIT_USD`), and a spending limit on the Claude account | Production uses Claude |
| 7 | Practise a restore and a failed release | Proves sections 5 and 6 |

**Later, not in v1:** the read-only API for the website. It would be one more ECS service (or a Lambda function with API Gateway), using a database user that can only read published summaries. PDFs over 10 pages need no new AWS resources.

## 9. Decisions for you

| Decision | Options | Recommendation |
|---|---|---|
| **Overall approach** | Option 1 (one server) or option 2 (managed services) | Option 2 for real use. Option 1 is cheaper, but only suits a trial |
| **ClickHouse** | ClickHouse Cloud, or our own EC2 server | ClickHouse Cloud. Langfuse recommends it, and lists a single ClickHouse container as for development only. EC2 saves up to about US$130 a month, but you patch it and back it up |
| **Second database copy** | Now or later | Later, with the website |
| **Test environment** | None, always on, or switched off when idle | Switched off when idle |
| **Claude access** | Claude API, or Claude through Amazon Bedrock | Claude API, which is what was built and tested. Bedrock would need a new adapter and a new evaluation run |

## 10. Sources

- [S3 Files with ECS](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/s3files-volumes.html), its [limits](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-quotas.html) and [how it synchronises](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-synchronization.html)
- [ECS container settings, including the stop time](https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html)
- [Langfuse on ECS Fargate](https://langfuse.com/resources/engineering/deploy-langfuse-aws-ecs-fargate), [minimum sizes](https://langfuse.com/self-hosting/configuration/scaling), [ClickHouse options](https://langfuse.com/self-hosting/deployment/infrastructure/clickhouse) and [Langfuse's AWS Terraform module](https://github.com/langfuse/langfuse-terraform-aws)
- [ClickHouse Cloud prices](https://clickhouse.com/pricing)
- AWS prices: the public [AWS Price List](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html) files for `ap-southeast-2`
