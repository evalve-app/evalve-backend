"""The one ECR repository of the agent images, as the preflight of a Loop on Fargate reads it.

The backend asks with the instance role. Like each AWS call of the backend, the call is not repeated:
the caller of the route repeats it.
"""

import logging
from asyncio import to_thread

from botocore.exceptions import BotoCoreError, ClientError

from evalve_backend.aws import ClientFactory
from evalve_backend.loop_steps import StepUnavailable
from evalve_backend.settings import Settings

logger = logging.getLogger(__name__)


class AgentImageRepository:
    def __init__(self, settings: Settings, make_client: ClientFactory):
        assert settings.aws_region and settings.agent_image_repository
        self._region = settings.aws_region
        self._registry_id = settings.agent_image_registry_id
        self._name = settings.agent_image_repository_name
        self._make_client = make_client

    async def has_image(self, digest: str) -> bool:
        """Whether the repository holds the image with this digest. Raises StepUnavailable when AWS
        refuses or does not answer."""
        return await to_thread(self._has_image, digest)

    def _has_image(self, digest: str) -> bool:
        try:
            ecr = self._make_client("ecr", self._region, None)
            ecr.describe_images(registryId=self._registry_id, repositoryName=self._name,
                                imageIds=[{"imageDigest": digest}])
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code == "ImageNotFoundException":
                return False
            # The message of an AWS error can quote the request, so only its code is logged.
            logger.warning("AWS refused to describe an agent image (%s).", code)
            raise StepUnavailable from None
        except BotoCoreError as error:
            logger.warning("AWS did not describe an agent image (%s).", type(error).__name__)
            raise StepUnavailable from None
        return True
