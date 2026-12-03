# Copyright (C) 2019 Sebastian Pipping <sebastian@pipping.org>
# Licensed under GNU Affero GPL v3 or later

import datetime
import json
from http import HTTPStatus
from itertools import product
from textwrap import dedent
from unittest.mock import patch

import yaml
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.timezone import now
from parameterized import parameterized

from jawanndenn.models import (
    MAX_LENGTH_POLL_OPTION_NAME,
    MAX_LENGTH_TITLE,
    MAX_LENGTH_VOTER_NAME,
    Ballot,
    Poll,
)
from jawanndenn.tests.factories import BallotFactory, PollFactory, PollOptionFactory, VoteFactory
from jawanndenn.tests.helpers import RELEASE_SAVEPOINT, SAVEPOINT, SELECT


class AdminLoginPageTest(TestCase):
    def test(self):
        url = reverse("admin:index")
        response = self.client.get(url, follow=True)
        self.assertContains(response, "Django administration")


class IndexGetViewTest(TestCase):
    def test(self):
        url = reverse("frontpage")

        response = self.client.get(url)

        self.assertContains(response, "Create a new poll")


class PollPostViewTest(TestCase):
    url = reverse("poll-creation")

    @parameterized.expand(
        [
            (": neither well-formed YAML nor JSON",),
            ("---\n---",),
        ]
    )
    def test_malformed(self, config: str):
        data = {
            "config": config,
        }
        before_creation = timezone.now()

        response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertFalse(Poll.objects.filter(created__gte=before_creation).exists())

    @parameterized.expand(
        [
            # NOTE: "&" gets replaced by "&amp;" which exceeds length
            ("x" * (MAX_LENGTH_TITLE // len("x")), True),
            ("&lt;" * (MAX_LENGTH_TITLE // len("&lt;")), False),
        ]
    )
    def test_maximum_title_length_after_processing(self, title, expected_success):
        data = {
            "config": json.dumps(
                {
                    "lifetime": "month",
                    "options": ["option1"],
                    "title": title,
                }
            ),
        }
        before_creation = timezone.now()

        response = self.client.post(self.url, data)

        self.assertEqual(
            response.status_code, HTTPStatus.FOUND if expected_success else HTTPStatus.BAD_REQUEST
        )
        self.assertEqual(
            Poll.objects.filter(created__gte=before_creation).exists(), expected_success
        )

    @parameterized.expand(
        [
            ("month", datetime.date(2020, 9, 16)),
            ("week", datetime.date(2020, 8, 23)),
        ]
    )
    def test_lifetime_sets_expires_at_properly(self, lifetime, expected_expiry_date):
        created_at = now().replace(2020, 8, 16)
        data = {
            "config": json.dumps(
                {
                    "lifetime": lifetime,
                    "options": ["option1", "option2"],
                    "title": "title1",
                }
            ),
        }

        with patch.object(timezone, "now", return_value=created_at):
            response = self.client.post(self.url, data)

        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        poll = Poll.objects.get(created=created_at)
        self.assertEqual(response.url, poll.get_absolute_url())
        self.assertEqual(poll.expires_at.date(), expected_expiry_date)

    @parameterized.expand(
        product(
            [
                ("JSON", json.dumps),
                ("YAML", yaml.dump),
            ],
            [
                ("Some short title", ["Option One", "Option Two"], HTTPStatus.FOUND),
                (
                    "Some short title",
                    ["Option One", "X" * MAX_LENGTH_POLL_OPTION_NAME],
                    HTTPStatus.FOUND,
                ),
                (
                    "Some short title",
                    ["Option One", "X" * (MAX_LENGTH_POLL_OPTION_NAME + 1)],
                    HTTPStatus.BAD_REQUEST,
                ),
                ("X" * MAX_LENGTH_TITLE, ["Option One", "Option Two"], HTTPStatus.FOUND),
                (
                    "X" * (MAX_LENGTH_TITLE + 1),
                    ["Option One", "Option Two"],
                    HTTPStatus.BAD_REQUEST,
                ),
            ],
        )
    )
    def test_well_formed(
        self, label__dump_function, poll_title__poll_option_names__expected_status
    ):
        _label, dump_function = label__dump_function
        poll_title, poll_option_names, expected_status = (
            poll_title__poll_option_names__expected_status
        )

        data = {
            "config": dump_function(
                {
                    "title": poll_title,
                    "options": poll_option_names,
                }
            ),
        }
        before_creation = timezone.now()

        response = self.client.post(self.url, data)

        if expected_status == HTTPStatus.FOUND:
            poll = Poll.objects.get(created__gte=before_creation)
            self.assertEqual(
                list(poll.options.order_by("position").values_list("name", flat=True)),
                poll_option_names,
            )
            self.assertEqual(poll.title, poll_title)

            self.assertEqual(response.url, poll.get_absolute_url())

        self.assertEqual(response.status_code, expected_status)

    def test_json_with_tabs(self):
        # For some reason, the YAML parser crashes on this one, but the JSON parser does not
        data = {
            "config": dedent("""\
                {
                    "title": "title1",
                    "options": [
                    \t"one",
                    \t"two"
                    ]
                }
            """),
        }
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)


class PollDataGetViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.poll = PollFactory()
        cls.poll_options = [PollOptionFactory(poll=cls.poll) for _ in range(3)]
        cls.votes_of_ballot = {}

        for user_index in range(2):
            ballot = BallotFactory(poll=cls.poll)
            for option_index, option in enumerate(cls.poll_options):
                vote = VoteFactory(ballot=ballot, option=option, yes=(option_index == user_index))
                cls.votes_of_ballot.setdefault(ballot, []).append(vote)

    def test_poll_exists(self):
        url = reverse("poll-data", args=[self.poll.slug])
        expected_data = {
            "config": {
                "options": [option.name for option in self.poll_options],
                "title": self.poll.title,
            },
            "votes": [
                [ballot.voter_name, [v.yes for v in votes]]
                for ballot, votes in self.votes_of_ballot.items()
            ],
        }

        with self.assertNumQueries(
            SAVEPOINT
            + SELECT("poll")
            + SELECT("poll option names")
            + SELECT("votes + ballots")
            + RELEASE_SAVEPOINT
        ):
            response = self.client.get(url)

        actual_data = yaml.safe_load(response.content)
        self.assertEqual(actual_data, expected_data)
        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_poll_does_not_exist(self):
        url = reverse("poll-data", args=["whatever"])

        response = self.client.get(url)

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)


class PollGetViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.poll = PollFactory()

    def test_poll_exists(self):
        url = self.poll.get_absolute_url()

        response = self.client.get(url)

        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_poll_does_not_exist(self):
        url = reverse("poll-detail", args=["no_such_poll"])

        response = self.client.get(url)

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)


class VotePostViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.poll = PollFactory()
        for _ in range(3):
            PollOptionFactory(poll=cls.poll)

    @parameterized.expand(
        [
            ("Maria", HTTPStatus.FOUND),
            ("X" * MAX_LENGTH_VOTER_NAME, HTTPStatus.FOUND),
            ("X" * (MAX_LENGTH_VOTER_NAME + 1), HTTPStatus.BAD_REQUEST),
            (None, HTTPStatus.BAD_REQUEST),
        ]
    )
    def test_poll_exists(self, voter_name, expected_status):
        url = reverse("vote", args=[self.poll.slug])
        data = {
            "option0": "on",
            "option1": "off",
            "option2": "indeterminate",
        }
        if voter_name is not None:
            data["voterName"] = voter_name

        response = self.client.post(url, data)

        if expected_status == HTTPStatus.FOUND:
            ballot = Ballot.objects.get(poll=self.poll)
            self.assertEqual(
                list(ballot.votes.order_by("option__position").values_list("yes", flat=True)),
                [True, False, None],
            )
            self.assertEqual(response.url, self.poll.get_absolute_url())

        self.assertEqual(response.status_code, expected_status)

    def test_poll_does_not_exist(self):
        url = reverse("vote", args=["no_such_poll"])
        data = {}

        response = self.client.post(url, data)

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
