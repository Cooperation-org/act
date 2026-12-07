import io
import json
import shutil
import tempfile
from email.message import EmailMessage
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from campaigns.models import Org, VolunteerProfile

from .intake import add_file, add_reference, kind_for
from .models import (Artifact, ArtifactKind, Collection, Source, SourceKind, Story, StoryBlock,
                     StoryStatus, Tag, TagGroup)
from .spouts import drive_folder_id, file_email, import_claims, parse_email

MEDIA = tempfile.mkdtemp()


def png_bytes(color="red"):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


_MEDIA_CACHE = {}


def media_bytes(ext):
    """A real, tiny recording (.mov, .mp4, .m4a, .wav) made by ffmpeg, so intake can open it.
    A .mov carries a made-up place, as an iPhone's does."""
    if ext not in _MEDIA_CACHE:
        import subprocess
        video = ext in (".mov", ".mp4")
        src = ["-f", "lavfi", "-i", "color=c=red:s=32x32:d=0.3"] if video else ["-f", "lavfi", "-i", "sine=d=0.3"]
        with tempfile.NamedTemporaryFile(suffix=ext) as out:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *src, "-metadata", "location=+37.7749-122.4194/",
                            "-metadata", "creation_time=2026-05-04T10:00:00Z", out.name], check=True)
            _MEDIA_CACHE[ext] = open(out.name, "rb").read()
    return _MEDIA_CACHE[ext]


@override_settings(MEDIA_ROOT=MEDIA)
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        User = get_user_model()
        self.org = Org.objects.create(slug="o1", name="Org One", website="https://org-one.example")
        self.other = Org.objects.create(slug="o2", name="Org Two")
        self.user = User.objects.create_user("lead", "lead@example.org", "pw-123456789")
        VolunteerProfile.objects.create(user=self.user, org=self.org, is_approver=True)
        self.upload = Source.objects.create(org=self.org, kind=SourceKind.UPLOAD)


class IntakeTests(Base):
    def test_same_file_twice_is_one_artifact(self):
        data = png_bytes()
        a, created = add_file(self.org, data=data, filename="a.png", source=self.upload, words="first")
        b, created2 = add_file(self.org, data=data, filename="b.png", source=self.upload, words="second")
        self.assertTrue(created)
        self.assertFalse(created2)
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Artifact.objects.filter(org=self.org).count(), 1)
        a.refresh_from_db()
        self.assertIn("first", a.words)
        self.assertIn("second", a.words)

    def test_same_file_in_two_orgs_is_two_artifacts(self):
        data = png_bytes()
        add_file(self.org, data=data, filename="a.png")
        add_file(self.other, data=data, filename="a.png")
        self.assertEqual(Artifact.objects.count(), 2)

    def test_kind_from_type(self):
        self.assertEqual(kind_for("image/jpeg"), ArtifactKind.PHOTO)
        self.assertEqual(kind_for("video/mp4"), ArtifactKind.VIDEO)
        self.assertEqual(kind_for("audio/m4a"), ArtifactKind.VOICE)
        self.assertEqual(kind_for("", "report.pdf"), ArtifactKind.FILE)

    def test_generic_type_is_settled_by_the_extension(self):
        for ctype in ("application/octet-stream", "binary/octet-stream", "", "Application/Octet-Stream; charset=binary"):
            self.assertEqual(kind_for(ctype, "IMG_0042.HEIC"), ArtifactKind.PHOTO, ctype)
            self.assertEqual(kind_for(ctype, "IMG_0043.MOV"), ArtifactKind.VIDEO, ctype)
            self.assertEqual(kind_for(ctype, "Voice Memo 12.m4a"), ArtifactKind.VOICE, ctype)
        for name, kind in (("a.heif", ArtifactKind.PHOTO), ("a.JPG", ArtifactKind.PHOTO), ("a.dng", ArtifactKind.PHOTO),
                           ("clip.mp4", ArtifactKind.VIDEO), ("clip.3gp", ArtifactKind.VIDEO), ("clip.webm", ArtifactKind.VIDEO),
                           ("note.caf", ArtifactKind.VOICE), ("note.amr", ArtifactKind.VOICE), ("note.mp3", ArtifactKind.VOICE),
                           ("notes.txt", ArtifactKind.TEXT)):
            self.assertEqual(kind_for("application/octet-stream", name), kind, name)

    def test_generic_type_with_nothing_to_go_on_stays_a_file(self):
        for name in ("", "archive", "report.pdf", "data.xyz", "photo.heic.zip", ".hidden"):
            self.assertEqual(kind_for("application/octet-stream", name), ArtifactKind.FILE, name)

    def test_a_real_type_is_never_overruled_by_the_extension(self):
        self.assertEqual(kind_for("image/png", "oops.mov"), ArtifactKind.PHOTO)
        self.assertEqual(kind_for("application/pdf", "scan.jpg"), ArtifactKind.FILE)
        self.assertEqual(kind_for("audio/mp4", "memo.mov"), ArtifactKind.VOICE)

    def test_add_file_files_an_iphone_upload_by_what_it_is(self):
        for name, kind in (("IMG_1.HEIC", ArtifactKind.PHOTO), ("IMG_2.MOV", ArtifactKind.VIDEO), ("Memo.m4a", ArtifactKind.VOICE)):
            data = name.encode() if name.endswith("HEIC") else media_bytes(name[-4:].lower())
            a, _ = add_file(self.org, data=data, filename=name, content_type="application/octet-stream")
            self.assertEqual(a.kind, kind, name)

    def test_an_iphone_upload_through_the_send_page_is_filed_by_what_it_is(self):
        self.client.force_login(self.user)
        for name, kind in (("IMG_3.HEIC", ArtifactKind.PHOTO), ("IMG_4.MOV", ArtifactKind.VIDEO), ("Memo 2.m4a", ArtifactKind.VOICE)):
            data = name.encode() if name.endswith("HEIC") else media_bytes(name[-4:].lower())
            f = SimpleUploadedFile(name, data, content_type="application/octet-stream")
            self.client.post(reverse("artifacts:send"), {"files": [f]})
            self.assertEqual(Artifact.objects.get(org=self.org, filename=name).kind, kind, name)

    def test_words_kept_verbatim(self):
        words = "  She opened the shop on Main St.\n\nFirst day: 40 customers!  "
        a, _ = add_file(self.org, data=b"x", filename="n.txt", words=words)
        self.assertEqual(a.words, words)


def jpeg_with_exif(width=60, height=40):
    """A photo that says where it was taken, what took it, when, and which way is up."""
    from PIL import Image
    im = Image.new("RGB", (width, height), (200, 30, 30))
    ex = im.getexif()
    ex[0x0112] = 6                        # which way is up
    ex[0x010F] = "Phone Co"                # what took it
    ex[0x0132] = "2026:10:01 12:30:45"    # when it was taken
    gps = ex.get_ifd(0x8825)
    gps[1] = "N"
    gps[2] = (33.4,)
    gps[3] = "E"
    gps[4] = (110.5,)
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=ex)
    return buf.getvalue()


class PhotoMetadataTests(Base):
    def test_a_photo_keeps_no_place_of_its_own(self):
        a, _ = add_file(self.org, data=jpeg_with_exif(), filename="IMG_1.jpg", content_type="image/jpeg")
        with a.file.open("rb") as fh:
            with Image.open(fh) as im:
                self.assertEqual(dict(im.getexif()), {})
                self.assertEqual(dict(im.getexif().get_ifd(0x8825)), {})

    def test_the_bytes_we_keep_hold_no_exif_at_all(self):
        a, _ = add_file(self.org, data=jpeg_with_exif(), filename="IMG_1.jpg", content_type="image/jpeg")
        with a.file.open("rb") as fh:
            self.assertNotIn(b"Exif\x00\x00", fh.read())

    def test_the_date_the_photo_was_taken_is_kept_in_the_record(self):
        a, _ = add_file(self.org, data=jpeg_with_exif(), filename="IMG_1.jpg", content_type="image/jpeg")
        self.assertEqual(a.happened_at.date().isoformat(), "2026-10-01")

    def test_the_way_up_the_camera_asked_for_is_in_the_pixels(self):
        a, _ = add_file(self.org, data=jpeg_with_exif(), filename="IMG_1.jpg", content_type="image/jpeg")
        with a.file.open("rb") as fh:
            with Image.open(fh) as im:
                self.assertEqual(im.size, (40, 60))

    def test_the_same_photo_twice_is_one_artifact(self):
        data = jpeg_with_exif()
        a, created = add_file(self.org, data=data, filename="a.jpg", content_type="image/jpeg")
        b, created2 = add_file(self.org, data=data, filename="b.jpg", content_type="image/jpeg")
        self.assertTrue(created)
        self.assertFalse(created2)
        self.assertEqual(a.pk, b.pk)

    def test_a_photo_uploaded_through_the_send_page_is_stored_without_its_place(self):
        self.client.force_login(self.user)
        f = SimpleUploadedFile("IMG_2.jpg", jpeg_with_exif(), content_type="image/jpeg")
        self.client.post(reverse("artifacts:send"), {"files": [f]})
        a = Artifact.objects.get(org=self.org, filename="IMG_2.jpg")
        with a.file.open("rb") as fh:
            with Image.open(fh) as im:
                self.assertEqual(dict(im.getexif().get_ifd(0x8825)), {})


class FileAccessTests(Base):
    def setUp(self):
        super().setUp()
        self.a, _ = add_file(self.org, data=png_bytes(), filename="private.png", content_type="image/png")
        self.url = self.a.file.url

    def test_the_address_alone_does_not_open_a_private_photo(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_the_org_sees_its_own_photo(self):
        self.client.force_login(self.user)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "image/png")
        self.assertEqual(b"".join(r.streaming_content), png_bytes())

    def test_another_org_gets_nothing(self):
        other = get_user_model().objects.create_user("other", "other@example.org", "pw-123456789")
        VolunteerProfile.objects.create(user=other, org=self.other)
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_published_story_shows_its_photo_to_anyone(self):
        s = Story.objects.create(org=self.org, title="Our year", slug="our-year", status=StoryStatus.PUBLISHED)
        StoryBlock.objects.create(story=s, artifact=self.a)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Cache-Control"], "public, max-age=300")

    def test_a_draft_story_keeps_its_photo_to_itself(self):
        s = Story.objects.create(org=self.org, title="Draft", slug="draft")
        StoryBlock.objects.create(story=s, artifact=self.a)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_a_video_can_be_played_from_the_middle(self):
        v, _ = add_file(self.org, data=media_bytes(".mp4"), filename="clip.mp4", content_type="video/mp4")
        stored = v.file.open("rb").read()
        self.client.force_login(self.user)
        r = self.client.get(v.file.url, HTTP_RANGE="bytes=10-19")
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r["Content-Range"], f"bytes 10-19/{len(stored)}")
        self.assertEqual(b"".join(r.streaming_content), stored[10:20])

    def test_a_file_that_is_not_a_photo_is_not_shown_in_the_browser(self):
        h, _ = add_file(self.org, data=b"<script>alert(1)</script>", filename="note.html",
                        content_type="text/html")
        self.client.force_login(self.user)
        r = self.client.get(h.file.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", r["Content-Disposition"])


class EmailTests(Base):
    def _mail(self, with_photo=True):
        m = EmailMessage()
        m["From"] = "Program Lead <lead@example.org>"
        m["To"] = "stories-o1@intake.example"
        m["Subject"] = "Opening day"
        m["Date"] = "Tue, 13 Oct 2026 10:00:00 +0000"
        m["Message-ID"] = "<abc@example.org>"
        m.set_content("Line out the door.")
        if with_photo:
            m.add_attachment(png_bytes("blue"), maintype="image", subtype="png", filename="door.png")
        return m.as_bytes()

    def test_parse(self):
        p = parse_email(self._mail())
        self.assertEqual(p["sender"], "lead@example.org")
        self.assertEqual(p["message_id"], "<abc@example.org>")
        self.assertEqual(p["words"], "Line out the door.")
        self.assertEqual(len(p["files"]), 1)
        self.assertEqual(p["files"][0][0], "door.png")

    def test_file_email_makes_photo_artifact_with_words(self):
        src = Source.objects.create(org=self.org, kind=SourceKind.EMAIL, config={"address": "stories-o1@intake.example"})
        made = file_email(src, parse_email(self._mail()))
        a = made[0][0]
        self.assertEqual(a.kind, ArtifactKind.PHOTO)
        self.assertEqual(a.sent_by, "lead@example.org")
        self.assertIn("Opening day", a.words)
        self.assertIn("Line out the door.", a.words)
        self.assertEqual(a.happened_at.year, 2026)
        # the same email again changes nothing
        file_email(src, parse_email(self._mail()))
        self.assertEqual(Artifact.objects.filter(org=self.org).count(), 1)

    def test_an_iphone_attachment_with_a_generic_type_is_still_a_photo(self):
        m = EmailMessage()
        m["From"] = "Program Lead <lead@example.org>"
        m["To"] = "stories-o1@intake.example"
        m["Subject"] = "From my phone"
        m["Message-ID"] = "<iphone@example.org>"
        m.set_content("Sent from my iPhone")
        m.add_attachment(b"not really a heic", maintype="application", subtype="octet-stream", filename="IMG_7788.HEIC")
        m.add_attachment(media_bytes(".mov"), maintype="application", subtype="octet-stream", filename="IMG_7789.MOV")
        src = Source.objects.create(org=self.org, kind=SourceKind.EMAIL, config={"address": "stories-o1@intake.example"})
        made = file_email(src, parse_email(m.as_bytes()))
        self.assertEqual([a.kind for a, _ in made], [ArtifactKind.PHOTO, ArtifactKind.VIDEO])

    def test_email_without_files_is_a_text_artifact(self):
        src = Source.objects.create(org=self.org, kind=SourceKind.EMAIL)
        made = file_email(src, parse_email(self._mail(with_photo=False)))
        self.assertEqual(made[0][0].kind, ArtifactKind.TEXT)


class LinkedClaimsTests(Base):
    def test_import_claims(self):
        src = Source.objects.create(org=self.org, kind=SourceKind.LINKEDCLAIMS,
                                    config={"subject": "https://org-one.example"})
        body = {"claims": [{"id": 7, "claim": "ENDORSES", "statement": "They helped me start.",
                            "sourceURI": "https://example.org/u/1", "effectiveDate": "2026-09-21T00:00:00.000Z"}],
                "pagination": {"totalPages": 1}}
        resp = mock.Mock(status_code=200, json=lambda: body)
        with mock.patch("artifacts.spouts.requests.get", return_value=resp) as get:
            self.assertEqual(import_claims(src), (1, 0))
            self.assertEqual(import_claims(src), (0, 1))
        self.assertIn("/api/claims/subject/https://org-one.example", get.call_args[0][0])
        a = Artifact.objects.get(org=self.org, kind=ArtifactKind.CLAIM)
        self.assertEqual(a.claim_id, 7)
        self.assertEqual(a.words, "They helped me start.")
        self.assertTrue(a.source_url.endswith("/claims/7"))


class DriveTests(TestCase):
    def test_folder_id_from_link(self):
        self.assertEqual(drive_folder_id("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp?usp=sharing"),
                         "1AbCdEfGhIjKlMnOp")
        self.assertEqual(drive_folder_id("https://drive.google.com/open?id=1AbCdEfGhIjKlMnOp"), "1AbCdEfGhIjKlMnOp")
        self.assertEqual(drive_folder_id("not a link"), "")


class DriveImportTests(Base):
    PAGE = ('<div class="flip-list"><div class="flip-entry" id="entry-F1"><div class="flip-entry-info">'
            '<a href="https://drive.google.com/file/d/FILEID00001/view?usp=drive_web" target="_blank">'
            '<div class="flip-entry-list-icon"><img src="https://drive-thirdparty.googleusercontent.com/16/type/image/png" alt=""/></div>'
            '<div class="flip-entry-title">shop &amp; sign.png</div></a></div></div>'
            '<div class="flip-entry" id="entry-D1"><div class="flip-entry-info">'
            '<a href="https://docs.google.com/document/d/DOCID000001/edit" target="_blank">'
            '<div class="flip-entry-title">A Google Doc</div></a></div></div></div>')

    def test_public_folder_import_copies_files_once(self):
        src = Source.objects.create(org=self.org, kind=SourceKind.DRIVE, config={"folder_id": "FOLDER00001"})
        listing = mock.Mock(status_code=200, text=self.PAGE)
        file = mock.Mock(status_code=200, content=png_bytes("green"), headers={"Content-Type": "image/png"})
        doc = mock.Mock(status_code=200, content=b"%PDF-1.4\n%%EOF\n", headers={"Content-Type": "application/pdf"})
        with override_settings(ACT_GOOGLE_API_KEY=""), \
                mock.patch("artifacts.spouts.requests.get", side_effect=[listing, file, doc, listing]) as get:
            from .spouts import import_drive
            self.assertEqual(import_drive(src), (2, 0))
            self.assertEqual(import_drive(src), (0, 2))
        self.assertEqual(get.call_args_list[2].args[0], "https://docs.google.com/document/d/DOCID000001/export")
        a = Artifact.objects.get(org=self.org, source_ref="FILEID00001")
        self.assertEqual(a.filename, "shop & sign.png")
        self.assertEqual(a.kind, ArtifactKind.PHOTO)
        d = Artifact.objects.get(org=self.org, source_ref="DOCID000001")   # a Google Doc is copied as PDF
        self.assertEqual(d.filename, "A Google Doc.pdf")


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_signed_out_goes_to_signin(self):
        self.client.logout()
        r = self.client.get(reverse("artifacts:library"))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("artifacts:signin"), r["Location"])

    def test_sign_out_from_account_menu(self):
        r = self.client.get(reverse("artifacts:library"))
        self.assertContains(r, reverse("artifacts:signout"))
        self.client.get(reverse("artifacts:signout"))          # a GET does not sign out
        self.assertEqual(self.client.get(reverse("artifacts:library")).status_code, 200)
        self.client.post(reverse("artifacts:signout"))
        r = self.client.get(reverse("artifacts:library"))
        self.assertIn(reverse("artifacts:signin"), r["Location"])

    def test_start_creates_org_and_ways(self):
        User = get_user_model()
        u = User.objects.create_user("new", "new@example.org", "pw-123456789")
        self.client.force_login(u)
        self.assertRedirects(self.client.get(reverse("artifacts:library")), reverse("artifacts:start"))
        r = self.client.post(reverse("artifacts:start"), {"name": "Entrepreneurs Together", "website": "et.example"})
        self.assertRedirects(r, reverse("artifacts:send"))      # a new organization starts on Capture
        org = Org.objects.get(name="Entrepreneurs Together")
        self.assertEqual(org.website, "https://et.example")
        self.assertTrue(VolunteerProfile.objects.filter(user=u, org=org, is_approver=True).exists())
        self.assertTrue(Source.objects.filter(org=org, kind=SourceKind.EMAIL).exists())
        page = self.client.get(reverse("artifacts:ways")).content.decode()
        self.assertIn("Not switched on yet", page)
        self.assertRedirects(self.client.get(reverse("artifacts:home")), reverse("artifacts:send"))   # still empty

    def test_the_start_page_says_what_happens_next(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("artifacts:start")).content.decode()
        for needle in ("What is your organization called?", "Create and start", "What happens next", "You start on Capture", "Inbox"):
            self.assertIn(needle, page)
        self.assertNotIn("LinkedClaims about you", page)     # plain words, not the product's own name for it

    def test_upload_then_library(self):
        f = SimpleUploadedFile("shop.png", png_bytes(), content_type="image/png")
        self.client.post(reverse("artifacts:send"), {"files": [f], "words": "New shop", "happened_on": "2026-10-01"})
        a = Artifact.objects.get(org=self.org)
        self.assertEqual(a.kind, ArtifactKind.PHOTO)
        self.assertEqual(a.added_by, self.user)
        self.assertEqual(a.happened_at.date().isoformat(), "2026-10-01")
        page = self.client.get(reverse("artifacts:library")).content.decode()
        self.assertIn("New shop", page)

    def test_other_orgs_artifacts_are_invisible(self):
        theirs, _ = add_file(self.other, data=b"theirs", filename="t.txt", words="secret")
        self.assertEqual(self.client.get(reverse("artifacts:artifact", args=[theirs.pk])).status_code, 404)
        self.assertNotIn("secret", self.client.get(reverse("artifacts:library")).content.decode())

    def test_link_into_another_of_my_orgs_switches_to_it(self):
        third = Org.objects.create(slug="o3", name="Org Three")
        VolunteerProfile.objects.create(user=self.user, org=third)
        c = Collection.objects.create(org=third, name="Deck")
        a, _ = add_file(third, data=b"mine too", filename="m.txt", words="mine too")
        self.assertEqual(self.client.get(reverse("artifacts:collection", args=[c.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("artifacts:artifact", args=[a.pk])).status_code, 200)
        self.assertIn("mine too", self.client.get(reverse("artifacts:library")).content.decode())

    def test_collection_story_publish(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="one")
        b, _ = add_file(self.org, data=b"note", filename="b.txt", words="two")
        r = self.client.post(reverse("artifacts:library"), {"ids": [a.pk, b.pk], "action": "collect", "name": "Cohort"})
        c = Collection.objects.get(org=self.org, name="Cohort")
        self.assertRedirects(r, reverse("artifacts:collection", args=[c.pk]))
        r = self.client.post(reverse("artifacts:collection", args=[c.pk]), {"action": "story"})
        s = Story.objects.get(org=self.org)
        self.assertEqual(s.blocks.count(), 2)
        # draft is not public
        self.client.logout()
        self.assertEqual(self.client.get(reverse("artifacts:story", args=[s.slug])).status_code, 404)
        self.client.force_login(self.user)
        blocks = json.dumps([{"artifact": b.pk, "text": "Then this."}, {"artifact": a.pk, "text": ""},
                             {"artifact": None, "text": "The end."}])
        self.client.post(reverse("artifacts:story_edit", args=[s.slug]),
                         {"title": "Our year", "statement": "It worked.", "blocks": blocks, "action": "publish",
                          "confirmed": "1"})
        s.refresh_from_db()
        self.assertEqual(s.status, "published")
        self.assertEqual([x.artifact_id for x in s.blocks.all()], [b.pk, a.pk, None])
        self.client.logout()
        page = self.client.get(reverse("artifacts:story", args=[s.slug])).content.decode()
        self.assertIn("Our year", page)
        self.assertIn("The end.", page)

    def test_story_edit_ignores_other_orgs_artifacts(self):
        theirs, _ = add_file(self.other, data=b"theirs", filename="t.txt")
        s = Story.objects.create(org=self.org, title="T", slug="t")
        self.client.post(reverse("artifacts:story_edit", args=[s.slug]),
                         {"title": "T", "blocks": json.dumps([{"artifact": theirs.pk, "text": ""}])})
        self.assertEqual(StoryBlock.objects.filter(story=s).count(), 0)

    def test_manifest_has_share_target(self):
        m = json.loads(self.client.get(reverse("artifacts:manifest")).content)
        self.assertEqual(m["share_target"]["action"], "/share/")
        self.assertEqual(m["share_target"]["method"], "POST")

    def test_share_target_refuses_cross_site_post(self):
        r = self.client.post(reverse("artifacts:share"), {"text": "x"}, HTTP_SEC_FETCH_SITE="cross-site")
        self.assertEqual(r.status_code, 400)


class SortingTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_drive_subfolders_become_labels(self):
        from .spouts import import_drive
        src = Source.objects.create(org=self.org, kind=SourceKind.DRIVE, config={"folder_id": "ROOT0000001"})
        files = [{"id": "F1", "name": "a.png", "mime": "image/png", "size": 0, "url": "", "when": None, "by": "",
                  "folders": ("Lowell", "Demo Day")}]
        got = mock.Mock(status_code=200, headers={"Content-Type": "image/png"}, content=png_bytes())
        with mock.patch("artifacts.spouts._drive_public_files", return_value=iter(files)), \
                mock.patch("artifacts.spouts._drive_download", return_value=got):
            self.assertEqual(import_drive(src), (1, 0))
        a = Artifact.objects.get(org=self.org)
        self.assertEqual(sorted(t.name for t in a.tags.all()), ["demo day", "lowell"])

    def test_filter_needs_every_chosen_label(self):
        from .models import Tag, TagGroup
        a, _ = add_file(self.org, data=png_bytes("red"), filename="a.png")
        b, _ = add_file(self.org, data=png_bytes("blue"), filename="b.png")
        lowell = Tag.objects.create(org=self.org, name="lowell", group=TagGroup.PART)
        pitch = Tag.objects.create(org=self.org, name="pitch")
        a.tags.add(lowell, pitch)
        b.tags.add(pitch)
        r = self.client.get(reverse("artifacts:library"), {"tag": "pitch"})
        self.assertEqual(r.context["total"], 2)
        r = self.client.get(reverse("artifacts:library"), {"tag": "pitch", "part": "lowell"})
        self.assertEqual(r.context["total"], 1)
        self.assertContains(r, "Part of Org One")

    def test_artifact_page_saves_parts_and_labels(self):
        from .models import TagGroup
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        self.client.post(reverse("artifacts:artifact", args=[a.pk]), {"parts": "Lawrence", "tags": "market, food"})
        self.assertEqual({(t.name, t.group) for t in a.tags.all()},
                         {("lawrence", TagGroup.PART), ("market", ""), ("food", "")})

    def test_rename_onto_existing_label_merges(self):
        from .models import Tag
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        x = Tag.objects.create(org=self.org, name="demo-day")
        Tag.objects.create(org=self.org, name="demo day")
        a.tags.add(x)
        self.client.post(reverse("artifacts:labels"), {"pk": x.pk, "action": "save", "name": "demo day"})
        self.assertEqual([t.name for t in a.tags.all()], ["demo day"])

    @override_settings(ANTHROPIC_API_KEY="k")
    def test_ai_sort_labels_and_titles(self):
        from . import ai
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="Opening day in Lowell")
        reply = {"content": [{"type": "text", "text": json.dumps({"items": [
            {"id": a.pk, "title": "Ribbon cutting", "parts": ["Lowell"], "labels": ["opening", "ribbon"]}]})}]}
        with mock.patch("artifacts.ai.requests.post", return_value=mock.Mock(status_code=200, json=lambda: reply)) as post:
            self.assertEqual(ai.sort_artifacts(self.org, [a.pk]), 1)
        sent = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertTrue(any(c["type"] == "image" for c in sent))
        a.refresh_from_db()
        self.assertEqual(a.title, "Ribbon cutting")
        self.assertEqual({(t.name, t.group) for t in a.tags.all()}, {("lowell", "part"), ("opening", ""), ("ribbon", "")})
        self.assertEqual(len(a.ai_labels), 3)

    @override_settings(ANTHROPIC_API_KEY="k", MINIMAX_API_KEY="m")
    def test_falls_back_to_minimax_without_images(self):
        from . import ai
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="Opening day")
        ok = {"content": [{"type": "text", "text": json.dumps({"items": [{"id": a.pk, "title": "t", "labels": ["x"]}]})}]}
        calls = []

        def post(url, **kw):
            calls.append((url, kw["json"]["messages"][0]["content"]))
            if "anthropic.com" in url:
                return mock.Mock(status_code=400, text="credit balance is too low")
            return mock.Mock(status_code=200, json=lambda: ok)
        with mock.patch("artifacts.ai.requests.post", side_effect=post):
            self.assertEqual(ai.sort_artifacts(self.org, [a.pk]), 1)
        self.assertIn("minimax", calls[1][0])
        self.assertTrue(any(c["type"] == "image" for c in calls[0][1]))
        self.assertFalse(any(c["type"] == "image" for c in calls[1][1]))


class DirectEditTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_quick_archive_and_title(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        url = reverse("artifacts:artifact_quick", args=[a.pk])
        self.client.post(url, json.dumps({"status": "hidden", "title": "Ribbon"}), content_type="application/json")
        a.refresh_from_db()
        self.assertEqual((a.status, a.title), ("hidden", "Ribbon"))
        other, _ = add_file(self.other, data=png_bytes("blue"), filename="b.png")
        r = self.client.post(reverse("artifacts:artifact_quick", args=[other.pk]), "{}", content_type="application/json")
        self.assertEqual(r.status_code, 404)

    def test_story_autosave_leaves_no_flash(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        s = Story.objects.create(org=self.org, title="T", slug="t")
        r = self.client.post(reverse("artifacts:story_edit", args=[s.slug]),
                             {"title": "T2", "blocks": json.dumps([{"artifact": a.pk, "text": "hi"}]), "action": "save"},
                             HTTP_ACCEPT="application/json")
        self.assertEqual(r.json(), {"ok": True})
        self.assertEqual(s.blocks.get().text, "hi")
        r = self.client.get(reverse("artifacts:story_edit", args=[s.slug]))
        self.assertNotContains(r, "Saved.")


class TemplateTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        from datetime import datetime, timezone as tz
        self.a, _ = add_file(self.org, data=png_bytes("red"), filename="a.png",
                             happened_at=datetime(2026, 8, 3, tzinfo=tz.utc))
        self.b, _ = add_file(self.org, data=png_bytes("blue"), filename="b.png",
                             happened_at=datetime(2026, 9, 9, tzinfo=tz.utc))

    def test_timeline_from_dates_in_date_order_with_months(self):
        r = self.client.post(reverse("artifacts:stories"), {"template": "timeline", "since": "2026-08-01",
                                                            "until": "2026-09-30"})
        s = Story.objects.get(org=self.org)
        self.assertRedirects(r, reverse("artifacts:story_edit", args=[s.slug]), fetch_redirect_response=False)
        self.assertEqual((s.template, [b.artifact_id for b in s.blocks.all()]), ("timeline", [self.a.pk, self.b.pk]))
        self.assertEqual(s.title, "Org One, August 2026 to September 2026")
        page = self.client.get(reverse("artifacts:story", args=[s.slug]))
        self.assertContains(page, '<h2 class="month">August 2026</h2>')
        self.assertContains(page, '<h2 class="month">September 2026</h2>')

    def test_timeline_dates_narrow_it(self):
        self.client.post(reverse("artifacts:stories"), {"template": "timeline", "since": "2026-09-01"})
        self.assertEqual([b.artifact_id for b in Story.objects.get().blocks.all()], [self.b.pk])

    def test_one_page_for_a_label(self):
        from .models import Tag, TagGroup
        t = Tag.objects.create(org=self.org, name="lowell", group=TagGroup.PART)
        self.a.tags.add(t)
        self.client.post(reverse("artifacts:stories"), {"template": "onepage", "label": "part:lowell"})
        s = Story.objects.get()
        self.assertEqual((s.template, s.title, [b.artifact_id for b in s.blocks.all()]), ("onepage", "Lowell", [self.a.pk]))
        self.assertContains(self.client.get(reverse("artifacts:story", args=[s.slug])), 'class="pieces"')


class QRTests(Base):
    def test_ways_page_has_qr_to_send(self):
        self.client.force_login(self.user)
        r = self.client.get(reverse("artifacts:ways"))
        self.assertContains(r, "<svg")
        self.assertContains(r, "Scan with your phone")


class SlugTests(Base):
    def test_long_title_slug_cuts_at_a_word_and_fits(self):
        from .views import _unique_slug
        slug = _unique_slug(Story, "umbrella-collective Riverside Bike Repair, April 2026 to October 2026")
        self.assertEqual(slug, "umbrella-collective-riverside-bike-repair")
        self.assertLessEqual(len(slug), 50)


@override_settings(ACT_DEMO_ORG="o1")
class DemoTests(Base):
    def setUp(self):
        super().setUp()
        self.a, _ = add_file(self.org, data=png_bytes(), filename="a.png", source=self.upload, words="sample")
        from .models import Tag
        self.a.tags.add(Tag.objects.create(org=self.org, name="riverside", group="part"))
        s = Story.objects.create(org=self.org, title="S", slug="s", status="published")
        StoryBlock.objects.create(story=s, artifact=self.a, text="t")

    def test_visitor_gets_own_copy_signed_in(self):
        r = self.client.get(reverse("artifacts:demo"))
        self.assertRedirects(r, reverse("artifacts:library") + "?show=inbox", fetch_redirect_response=False)
        from .models import DemoCopy
        d = DemoCopy.objects.get()
        copy = Artifact.objects.get(org=d.org)
        self.assertEqual((copy.file.name, copy.words, [t.name for t in copy.tags.all()]),
                         (self.a.file.name, "sample", ["riverside"]))
        self.assertEqual(Story.objects.get(org=d.org).blocks.get().artifact, copy)
        page = self.client.get(reverse("artifacts:library"))
        self.assertContains(page, "Start your own")        # in the account sheet
        self.assertNotContains(page, 'class="demo-bar"')   # no strip across the top of every page
        self.assertContains(page, "A practice copy of a sample organization")
        # an edit in the copy leaves the sample alone
        self.client.post(reverse("artifacts:artifact_quick", args=[copy.pk]), '{"title": "mine"}', content_type="application/json")
        self.a.refresh_from_db()
        self.assertEqual(self.a.title, "")
        # the same visitor coming back gets the same copy
        self.client.get(reverse("artifacts:demo"))
        self.assertEqual(DemoCopy.objects.count(), 1)

    def test_old_copies_removed_but_sample_files_kept(self):
        import os
        from datetime import timedelta
        from django.utils import timezone
        from . import demo
        from .models import DemoCopy
        self.client.get(reverse("artifacts:demo"))
        d = DemoCopy.objects.get()
        own, _ = add_file(d.org, data=png_bytes("blue"), filename="mine.png")
        own_path = own.file.path
        self.assertEqual(demo.remove_old(now=timezone.now() + timedelta(hours=25)), 1)
        self.assertFalse(DemoCopy.objects.exists())
        self.assertFalse(os.path.exists(own_path))
        self.assertFalse(os.path.exists(os.path.dirname(os.path.dirname(os.path.dirname(own_path)))))
        self.assertTrue(os.path.exists(self.a.file.path))
        self.assertTrue(Artifact.objects.filter(pk=self.a.pk).exists())

    def test_start_your_own_signs_guest_out(self):
        self.client.get(reverse("artifacts:demo"))
        r = self.client.get(reverse("artifacts:demo_leave"))
        self.assertIn(reverse("artifacts:signin"), r["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)


class IconTests(TestCase):
    """Icons come from one sprite; a name that is not in it would show as a blank."""

    def _templates(self):
        import pathlib
        return sorted(pathlib.Path(__file__).parent.glob("templates/artifacts/*.html"))

    def test_every_icon_used_is_in_the_sprite(self):
        import re
        sprite = (self._templates()[0].parent / "_icons.html").read_text()
        have = set(re.findall(r'id="i-([a-z-]+)"', sprite))
        used = set()
        for f in self._templates():
            text = f.read_text()
            used |= set(re.findall(r'{% ic "([a-z-]+)"', text))
            used |= set(re.findall(r'href="#i-([a-z-]+)"', text))
        self.assertTrue(used, "no icons found")
        self.assertFalse(used - have, f"icons missing from the sprite: {sorted(used - have)}")

    def test_no_emoji_icons_in_templates(self):
        import re
        emoji = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2705\u2715]")
        for f in self._templates():
            self.assertIsNone(emoji.search(f.read_text()), f"emoji in {f.name}")


class ShellTests(Base):
    """The frame around every page: landmarks, one main, and the right place marked current."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_page_has_skip_link_and_one_main(self):
        page = self.client.get(reverse("artifacts:library")).content.decode()
        self.assertIn('href="#main"', page)
        self.assertEqual(page.count('<main id="main"'), 1)
        self.assertIn("viewport-fit=cover", page)

    def test_top_bar_marks_the_current_place(self):
        for name, label in (("library", "Library"), ("stories", "Stories"), ("collections", "Collections")):
            page = self.client.get(reverse(f"artifacts:{name}")).content.decode()
            nav = page.split('<nav class="topnav"')[1].split("</nav>")[0]
            self.assertEqual(nav.count('aria-current="page"'), 1, name)
            self.assertRegex(nav, rf'aria-current="page">{label}</a>', name)

    def test_phone_has_three_tabs_and_marks_the_current_one(self):
        page = self.client.get(reverse("artifacts:stories")).content.decode()
        tabs = page.split('<nav class="tabs"')[1].split("</nav>")[0]
        self.assertEqual(tabs.count("<a "), 3)
        for label in ("Capture", "My uploads", "Stories"):
            self.assertIn(f"<span>{label}</span>", tabs)
        self.assertRegex(tabs, r'aria-current="page"[^>]*>.*?<span>Stories</span>')
        self.assertEqual(tabs.count('aria-current="page"'), 1)

    def test_everything_else_is_in_the_account_sheet(self):
        page = self.client.get(reverse("artifacts:stories")).content.decode()
        sheet = page.split('<dialog class="sheet" id="account"')[1].split("</dialog>")[0]
        for place in ("send", "library", "stories", "collections", "ways", "labels"):
            self.assertIn(reverse(f"artifacts:{place}"), sheet, place)
        self.assertIn('data-open="account"', page)
        self.assertIn(">LE</button>", page)  # initials of lead@example.org

    def test_inbox_count_sits_beside_inbox(self):
        self.assertNotIn("&middot; 1", self.client.get(reverse("artifacts:stories")).content.decode())
        add_file(self.org, data=png_bytes("pink"), filename="p.png", source=self.upload)
        page = self.client.get(reverse("artifacts:stories")).content.decode()
        self.assertRegex(page, r'Inbox<span class="n">&middot; 1</span>')

    def test_signed_out_welcome_has_no_app_navigation(self):
        self.client.logout()
        page = self.client.get(reverse("artifacts:home")).content.decode()
        self.assertNotIn('class="tabs"', page)
        self.assertNotIn('class="rail"', page)


class SendUploadTests(Base):
    """The page's own script uploads with progress and gets JSON back; a plain form post still redirects."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def test_script_upload_gets_json_and_no_flash(self):
        f = SimpleUploadedFile("a.png", png_bytes("blue"), content_type="image/png")
        r = self.client.post(reverse("artifacts:send"), {"files": [f], "words": "Hello"}, **self.ajax)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["saved"], 1)
        self.assertEqual(data["message"], "Saved 1 item.")
        self.assertEqual(list(r.context["messages"]) if r.context else [], [])
        again = SimpleUploadedFile("a.png", png_bytes("blue"), content_type="image/png")
        r2 = self.client.post(reverse("artifacts:send"), {"files": [again]}, **self.ajax)
        self.assertEqual(r2.json()["saved"], 0)
        self.assertIn("already here", r2.json()["message"])

    def test_script_upload_with_nothing_is_a_plain_error(self):
        r = self.client.post(reverse("artifacts:send"), {}, **self.ajax)
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()["ok"])
        self.assertEqual(Artifact.objects.filter(org=self.org).count(), 0)

    def test_note_alone_is_saved(self):
        r = self.client.post(reverse("artifacts:send"), {"words": "Just a thought"}, **self.ajax)
        self.assertEqual(r.json()["message"], "Saved your note.")
        self.assertEqual(Artifact.objects.filter(org=self.org, kind=ArtifactKind.TEXT).count(), 1)

    def test_plain_form_post_still_redirects(self):
        f = SimpleUploadedFile("b.png", png_bytes("green"), content_type="image/png")
        r = self.client.post(reverse("artifacts:send"), {"files": [f]})
        self.assertRedirects(r, reverse("artifacts:send"))

    def test_page_offers_every_way_to_add_and_explains_a_disabled_send(self):
        page = self.client.get(reverse("artifacts:send")).content.decode()
        for needle in ('id="rec-photo"', 'id="rec-video"', 'id="rec-voice"', 'id="open-file"',
                       'data-open="link-sheet"', 'data-open="number-sheet"'):
            self.assertIn(needle, page)
        self.assertIn("What did you see today?", page)
        self.assertIn("Send to inbox", page)
        self.assertNotIn("Click a button", page)

    def test_the_camera_takes_the_screen_as_a_dialog_with_a_way_out(self):
        page = self.client.get(reverse("artifacts:send")).content.decode()
        self.assertRegex(page, r'<dialog id="cam" class="cam" aria-labelledby="cam-mode-text">')
        self.assertIn('aria-label="Close"', page)
        self.assertIn('id="cam-pick"', page)           # choose one you already have
        self.assertIn('id="cam-fallback" hidden role="alert"', page)
        self.assertIn("Up to 3 minutes", page)

    def test_say_something_has_words_tags_consent_and_a_date(self):
        page = self.client.get(reverse("artifacts:send")).content.decode()
        say = page.split('id="say"')[1]
        for needle in ('name="words"', 'name="tags"', 'name="consent"', 'name="happened_on"', 'role="switch"'):
            self.assertIn(needle, say)
        self.assertNotIn("transcri", page.lower())     # nothing here transcribes yet, so nothing says it does

    def test_tags_and_consent_travel_with_the_upload(self):
        f = SimpleUploadedFile("c.png", png_bytes("teal"), content_type="image/png")
        r = self.client.post(reverse("artifacts:send"), {"files": [f], "words": "Rosa", "tags": "mentoring, Food Business",
                                                         "consent": "on"}, **self.ajax)
        self.assertEqual(r.status_code, 200)
        a = Artifact.objects.get(org=self.org)
        self.assertEqual(sorted(t.name for t in a.tags.all()), ["food business", "mentoring"])
        self.assertTrue(a.consent)
        self.assertEqual(r.json()["items"][0]["title"], "Rosa")

    def test_without_the_switch_nobody_is_recorded_as_agreeing(self):
        f = SimpleUploadedFile("d.png", png_bytes("gold"), content_type="image/png")
        self.client.post(reverse("artifacts:send"), {"files": [f]}, **self.ajax)
        self.assertFalse(Artifact.objects.get(org=self.org).consent)

    def test_what_you_sent_shows_where_each_piece_stands(self):
        mine, _ = add_file(self.org, data=png_bytes("#101010"), filename="m1.png", source=self.upload, words="In a story one", added_by=self.user)
        signed, _ = add_file(self.org, data=png_bytes("#202020"), filename="m2.png", source=self.upload, words="Signed one", added_by=self.user)
        waiting, _ = add_file(self.org, data=png_bytes("#303030"), filename="m3.png", source=self.upload, words="Waiting one", added_by=self.user)
        add_file(self.org, data=png_bytes("#404040"), filename="m4.png", source=self.upload, words="Somebody else's")
        Story.objects.create(org=self.org, title="S", slug="s1")
        StoryBlock.objects.create(story=Story.objects.get(slug="s1"), artifact=mine, text="")
        Artifact.objects.filter(pk=signed.pk).update(claim_id=7, status="kept")
        Artifact.objects.filter(pk=mine.pk).update(status="kept")
        page = self.client.get(reverse("artifacts:send")).content.decode()
        self.assertIn("You sent this week", page)
        self.assertRegex(page, r'state-chip ">In a story<')
        self.assertRegex(page, r'state-chip signed">Signed<')
        self.assertRegex(page, r'state-chip inbox">In inbox<')
        self.assertNotIn("Somebody else", page)

    def test_when_nothing_is_from_this_week_it_says_recently(self):
        old, _ = add_file(self.org, data=png_bytes("#505050"), filename="o.png", source=self.upload, words="Old one", added_by=self.user)
        from datetime import timedelta
        from django.utils import timezone
        Artifact.objects.filter(pk=old.pk).update(received_at=timezone.now() - timedelta(days=30))
        page = self.client.get(reverse("artifacts:send")).content.decode()
        self.assertIn("You sent recently", page)
        self.assertIn("Old one", page)

    def test_a_phone_opens_on_capture_and_a_laptop_on_the_inbox(self):
        add_file(self.org, data=png_bytes("#606060"), filename="w.png", source=self.upload)
        phone = self.client.get(reverse("artifacts:home"), HTTP_USER_AGENT="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Mobile/15E148")
        self.assertRedirects(phone, reverse("artifacts:send"), fetch_redirect_response=False)
        laptop = self.client.get(reverse("artifacts:home"), HTTP_USER_AGENT="Mozilla/5.0 (X11; Linux x86_64) Chrome/130")
        self.assertRedirects(laptop, reverse("artifacts:library") + "?show=inbox", fetch_redirect_response=False)


class SampleOrgTests(Base):
    def test_the_sample_has_numbers_with_what_they_count_and_where_they_came_from(self):
        from django.core.management import call_command
        call_command("sample_org", self.org.slug, stdout=io.StringIO())
        n = Artifact.objects.filter(org=self.org, kind=ArtifactKind.DATA).get(title="40")
        self.assertEqual((n.about, n.source_ref, n.source_url), ("founders in the spring cohort", "Program roster, exported 1 Oct", ""))
        call_command("sample_org", self.org.slug, stdout=io.StringIO())      # safe to run again
        self.assertEqual(Artifact.objects.filter(org=self.org, kind=ArtifactKind.DATA).count(), 2)

    def test_the_sample_has_a_published_story_made_from_its_own_pieces(self):
        from django.core.management import call_command
        call_command("sample_org", self.org.slug, stdout=io.StringIO())
        call_command("sample_org", self.org.slug, stdout=io.StringIO())
        story = Story.objects.get(org=self.org)
        self.assertEqual((story.status, story.collection.name), ("published", "Spring cohort"))
        kinds = [b.artifact.kind if b.artifact else "paragraph" for b in story.blocks.select_related("artifact")]
        self.assertIn("data", kinds)
        self.assertEqual(len(kinds), 7)
        self.assertEqual(Collection.objects.filter(org=self.org).count(), 1)


class NumberTests(Base):
    """A number is kept with what it counts and where it came from, or it is not kept."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.post = lambda **d: self.client.post(reverse("artifacts:add_number"), d)

    def test_a_number_keeps_what_it_counts_and_where_it_came_from(self):
        r = self.post(value="40", what="Founders in the spring cohort", where="Program roster, exported 1 Oct")
        self.assertRedirects(r, reverse("artifacts:send"), fetch_redirect_response=False)
        a = Artifact.objects.get(org=self.org)
        self.assertEqual((a.kind, a.title, a.about, a.source_ref, a.added_by),
                         (ArtifactKind.DATA, "40", "Founders in the spring cohort", "Program roster, exported 1 Oct", self.user))

    def test_a_number_without_its_source_is_refused(self):
        self.post(value="40", what="Founders", where="")
        self.assertEqual(Artifact.objects.filter(org=self.org).count(), 0)

    def test_the_same_figure_twice_is_two_numbers(self):
        for _ in range(2):
            self.post(value="40", what="Founders", where="Roster")
        self.assertEqual(Artifact.objects.filter(org=self.org, kind=ArtifactKind.DATA).count(), 2)


class LibraryTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        add_file(self.org, data=png_bytes("red"), filename="a.png", content_type="image/png", source=self.upload, words="Bakery counter")
        add_file(self.org, data=b"note", filename="n.txt", content_type="text/plain", source=self.upload, words="Lease signed")
        self.page = lambda q="": self.client.get(reverse("artifacts:library") + q).content.decode()

    def test_segments_filter_by_type_and_mark_the_current_one(self):
        page = self.page()
        self.assertRegex(page, r'<a href="[^"]*"[^>]*aria-current="true">All</a>')
        self.assertIn(">Photos</a>", page)
        photos = self.page("?kind=photo")
        self.assertRegex(photos, r'aria-current="true">Photos</a>')
        self.assertIn("Bakery counter", photos)
        self.assertNotIn("Lease signed", photos)

    def test_filters_live_in_a_sheet_and_show_as_removable_pills(self):
        page = self.page()
        self.assertIn('<dialog id="filters" class="sheet"', page)
        self.assertIn('data-open="filters"', page)
        self.assertNotIn('class="pills"', page)
        tag = Tag.objects.create(org=self.org, name="opening", group=TagGroup.LABEL)
        Artifact.objects.get(org=self.org, kind=ArtifactKind.PHOTO).tags.add(tag)
        filtered = self.page("?tag=opening")
        self.assertIn('class="pills"', filtered)
        self.assertIn("Remove this filter", filtered)
        self.assertIn("Clear all", filtered)

    def test_search_keeps_the_other_filters(self):
        page = self.page("?kind=photo&sort=oldest")
        search = page.split('role="search"')[1].split("</form>")[0]
        self.assertIn('name="kind" value="photo"', search)
        self.assertIn('name="sort" value="oldest"', search)

    def test_inbox_is_what_nobody_has_looked_at_yet(self):
        Artifact.objects.filter(words="Lease signed").update(status="kept")
        inbox = self.page("?show=inbox")
        self.assertIn("Bakery counter", inbox)
        self.assertNotIn("Lease signed", inbox)
        nav = inbox.split('<nav class="topnav"')[1].split("</nav>")[0]
        self.assertRegex(nav, r'show=inbox"[^>]*aria-current="page"')
        self.assertIn("Lease signed", self.page())

    def test_signed_and_missing_consent_are_one_tap_each(self):
        Artifact.objects.filter(words="Lease signed").update(claim_id=9, consent=True)
        signed = self.page("?signed=yes")
        self.assertIn("Lease signed", signed)
        self.assertNotIn("Bakery counter", signed)
        missing = self.page("?consent=missing")
        self.assertIn("Bakery counter", missing)
        self.assertNotIn("Lease signed", missing)
        rail = self.page().split('aria-label="Filters"')[1].split("</aside>")[0]
        self.assertRegex(rail, r'role="checkbox" aria-checked="false"><span class="box"></span>Signed')
        self.assertRegex(self.page("?signed=yes").split('aria-label="Filters"')[1], r'aria-checked="true"><span class="box">.*?Signed')

    def test_the_page_offers_the_ways_to_add_above_the_grid(self):
        page = self.page()
        strip = page.split('aria-labelledby="add-title"')[1].split("</section>")[0]
        for needle in ("Upload files", "Add a link", "Add a number", "Drive folder", "Email it in"):
            self.assertIn(needle, strip)

    def test_a_piece_opens_beside_the_grid_as_a_fragment(self):
        a = Artifact.objects.get(words="Lease signed")
        frag = self.client.get(reverse("artifacts:artifact", args=[a.pk]) + "?panel=1").content.decode()
        self.assertNotIn("<html", frag)
        self.assertIn("Lease signed", frag)
        self.assertIn("Not signed yet", frag)
        self.assertIn("data-panel-close", frag)
        full = self.client.get(reverse("artifacts:artifact", args=[a.pk])).content.decode()
        self.assertIn("<html", full)

    def test_every_card_can_be_picked_and_says_if_it_is_signed(self):
        page = self.page()
        self.assertEqual(page.count('name="ids"'), 2)
        self.assertEqual(page.count("Not signed</span>"), 2)

    def test_my_uploads_marks_its_own_tab(self):
        page = self.page("?person=lead%40example.org")
        tabs = page.split('<nav class="tabs"')[1].split("</nav>")[0]
        self.assertRegex(tabs, r'aria-current="page"[^>]*>.*?<span>My uploads</span>')

    def test_nothing_here_yet_points_at_adding(self):
        Artifact.objects.filter(org=self.org).delete()
        page = self.page()
        self.assertIn("Nothing here yet", page)
        self.assertIn(reverse("artifacts:send"), page)


class PublicStoryTests(Base):
    def setUp(self):
        super().setUp()
        a = add_file(self.org, data=png_bytes("red"), filename="a.png", content_type="image/png", source=self.upload,
                     words="Opening morning", sent_by="private.person@example.org", added_by=self.user)[0]
        a.consent = True
        a.save()
        add_file(self.org, data=b"x", filename="n.txt", content_type="text/plain", source=self.upload, words="A note",
                 sent_by="private.person@example.org")
        self.story = Story.objects.create(org=self.org, title="First weeks", slug="first-weeks", status="published")
        for i, art in enumerate(Artifact.objects.filter(org=self.org).order_by("pk")):
            StoryBlock.objects.create(story=self.story, order=i, artifact=art)
        self.page = self.client.get(reverse("artifacts:story", args=["first-weeks"])).content.decode()

    def test_every_piece_says_how_it_arrived_and_who_agreed(self):
        self.assertIn("Sent from a phone or computer", self.page)
        self.assertIn("Everyone shown agreed", self.page)

    def test_how_it_was_made_lists_the_pieces_and_is_honest_about_signatures(self):
        self.assertIn("How this story was made", self.page)
        self.assertIn("Not signed yet", self.page)

    def test_public_page_never_shows_who_sent_it(self):
        self.assertNotIn("private.person@example.org", self.page)

    def test_story_page_has_one_main(self):
        self.assertEqual(self.page.count("<main"), 1)

    def test_no_side_stripe_on_quotes(self):
        self.assertNotRegex(self.page, r"border-left:\s*[3-9]px")

    def test_a_photo_can_be_checked_without_showing_who_sent_it(self):
        self.assertIn("Check this photo", self.page)
        card = self.page.split('<dl class="proof-card">')[1].split("</dl>")[0]
        for needle in ("Taken", "Came in", "Signed", "Consent", "Everyone shown agreed"):
            self.assertIn(needle, card)

    def test_the_footer_counts_signatures_honestly_and_offers_share_and_print(self):
        self.assertIn("0 of 2 pieces are signed.", self.page)
        self.assertIn('id="share"', self.page)
        self.assertIn("Download as PDF", self.page)
        Artifact.objects.filter(org=self.org).update(claim_id=5)
        page = self.client.get(reverse("artifacts:story", args=["first-weeks"])).content.decode()
        self.assertIn("Every piece in this story links to a signed record.", page)

    def test_a_number_is_a_card_with_its_source_and_whether_it_is_signed(self):
        n, _ = add_reference(self.org, kind=ArtifactKind.DATA, url="number:t1", title="40", source=self.upload,
                             source_ref="Program roster, exported 1 Oct")
        n.about = "founders in the spring cohort"
        n.save()
        StoryBlock.objects.create(story=self.story, order=9, artifact=n)
        page = self.client.get(reverse("artifacts:story", args=["first-weeks"])).content.decode()
        card = page.split('class="stat-card"')[1].split("</div>")[0]
        for needle in ("40", "founders in the spring cohort", "Source: Program roster, exported 1 Oct", "Not signed yet"):
            self.assertIn(needle, card)

    def test_the_masthead_names_the_collection_and_the_month(self):
        c = Collection.objects.create(org=self.org, name="Spring cohort")
        self.story.collection = c
        self.story.save()
        page = self.client.get(reverse("artifacts:story", args=["first-weeks"])).content.decode()
        self.assertRegex(page, r'class="eyebrow">Spring cohort &middot; [A-Z][a-z]+ 20\d\d<')

    def test_a_voice_note_has_a_player_that_works_without_script(self):
        v, _ = add_file(self.org, data=media_bytes(".wav"), filename="v.wav", content_type="audio/wav", source=self.upload, words="I almost gave up")
        StoryBlock.objects.create(story=self.story, order=8, artifact=v)
        page = self.client.get(reverse("artifacts:story", args=["first-weeks"])).content.decode()
        self.assertIn("data-hear", page)
        self.assertRegex(page, r"<audio id=\"hear-\d+\" src=\"[^\"]+\" controls")


class EditorTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        a = add_file(self.org, data=png_bytes("red"), filename="a.png", content_type="image/png", source=self.upload, words="Counter")[0]
        self.story = Story.objects.create(org=self.org, title="Our year", slug="our-year")
        StoryBlock.objects.create(story=self.story, order=0, artifact=a)
        StoryBlock.objects.create(story=self.story, order=1, text="The end.")
        self.url = reverse("artifacts:story_edit", args=["our-year"])
        self.page = lambda: self.client.get(self.url).content.decode()

    def test_every_piece_can_move_without_dragging(self):
        listed = self.page().split('<ol class="blocks"')[1].split("</ol>")[0]
        self.assertEqual(listed.count('class="move up"'), 2)
        self.assertEqual(listed.count('class="move down"'), 2)
        self.assertEqual(listed.count('aria-label="Take out of story"'), 2)

    def test_state_and_heading(self):
        page = self.page()
        self.assertIn('<h1 class="sr">Edit story: Our year</h1>', page)
        self.assertIn('class="status">Draft</span>', page)
        self.assertIn('name="action" value="publish"', page)
        self.story.status = "published"
        self.story.save()
        live = self.page()
        self.assertIn("Published</span>", live)
        self.assertIn("confirm(", live)  # unpublishing asks first

    def test_a_paragraph_is_labelled_as_one(self):
        self.assertIn("A paragraph", self.page())

    def test_the_pieces_sit_beside_the_story_and_the_story_reads_as_a_document(self):
        page = self.page()
        side = page.split('aria-label="Pieces"')[1].split("</aside>")[0]
        self.assertIn('id="pool"', side)
        self.assertIn("Everything you have", side)
        canvas = page.split('class="canvas"')[1]
        for needle in ("What this story shows", 'class="title-input"', "Drop a piece here, or start typing", 'class="preview"'):
            self.assertIn(needle, canvas)

    def test_the_story_helper_is_only_offered_when_it_is_switched_on(self):
        self.assertNotIn("Story helper", self.page())
        with mock.patch("artifacts.views.ai.enabled", return_value=True):
            self.assertIn("Story helper", self.page())

    def test_a_drafted_paragraph_waits_for_a_person_to_use_edit_or_discard_it(self):
        StoryBlock.objects.filter(story=self.story, text="The end.").update(by_ai=True)
        page = self.page()
        self.assertIn("Suggested by the story helper", page)
        for needle in ("use-ai", "edit-ai", "discard-ai"):
            self.assertIn(needle, page)
        StoryBlock.objects.filter(story=self.story).update(by_ai=False)
        self.assertNotIn("use-ai", self.page().split('<ol class="blocks"')[1].split("</ol>")[0])

    def test_publish_and_preview_stay_in_reach_at_every_width(self):
        bar = self.page().split('class="story-bar"')[1].split('<div class="builder">')[0]
        self.assertIn('name="action" value="publish"', bar)
        self.assertIn("Preview", bar)


class WelcomeTests(Base):
    def setUp(self):
        super().setUp()
        self.page = lambda: self.client.get(reverse("artifacts:home")).content.decode()

    def test_front_door_says_what_it_is_and_shows_the_real_screen(self):
        page = self.page()
        self.assertIn("Real moments.", page)
        self.assertIn("Sign in to start", page)
        self.assertRegex(page, r'<img src="[^"]*welcome-capture[^"]*\.png"[^>]*alt="[^"]{20,}"')
        for step in ("Capture", "Organize", "Share"):
            self.assertIn(f"<h3>{step}</h3>", page)

    def test_demo_link_only_when_a_demo_exists(self):
        self.assertNotIn("Try the demo", self.page())
        with override_settings(ACT_DEMO_ORG=self.org.slug):
            self.assertIn("Try the demo", self.page())


class LargeTextTests(TestCase):
    """Spacing and tap sizes are fixed, text is not, so a bigger text setting reflows instead of overflowing."""

    def css(self):
        import pathlib
        return (pathlib.Path(__file__).parent / "static/artifacts/kit.css").read_text()

    def test_gutters_do_not_grow_with_the_text(self):
        import re
        offenders = re.findall(r"(?<![\w-])(?:padding|margin|gap)(?:-[a-z]+)?: [^;}\n]*\d\.?\d*rem", self.css())
        self.assertEqual(offenders, [], "spacing in rem grows with the text setting; use the --s tokens or px")

    def test_tap_size_is_fixed(self):
        self.assertIn("--touch: 44px;", self.css())

    def test_motion_transparency_and_contrast_have_a_way_out(self):
        css = self.css()
        for query in ("prefers-reduced-motion", "prefers-reduced-transparency", "prefers-contrast"):
            self.assertIn(query, css)


class DemoTestFixes(Base):
    """What the 22 October demo test found broken."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def _story(self, *artifacts, status="draft"):
        s = Story.objects.create(org=self.org, title="S", slug=f"s-{Story.objects.count()}", status=status)
        for i, a in enumerate(artifacts):
            StoryBlock.objects.create(story=s, order=i, artifact=a)
        return s

    def test_a_broken_photo_is_not_kept(self):
        f = SimpleUploadedFile("broken.jpg", b"not a jpeg at all", content_type="image/jpeg")
        r = self.client.post(reverse("artifacts:send"), {"files": [f]}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.status_code, 400)
        self.assertIn("could not be opened", r.json()["error"])
        self.assertFalse(Artifact.objects.filter(filename="broken.jpg").exists())

    def test_a_broken_file_among_good_ones_is_named(self):
        bad = SimpleUploadedFile("broken.jpg", b"nope", content_type="image/jpeg")
        good = SimpleUploadedFile("good.png", png_bytes(), content_type="image/png")
        r = self.client.post(reverse("artifacts:send"), {"files": [bad, good]}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.json()["saved"], 1)
        self.assertIn("broken.jpg", r.json()["message"])

    def test_a_video_keeps_no_place(self):
        import subprocess
        a, _ = add_file(self.org, data=media_bytes(".mov"), filename="IMG_1.MOV", content_type="video/quicktime")
        self.assertEqual(a.happened_at.date().isoformat(), "2026-05-04")
        out = subprocess.run(["ffprobe", "-v", "error", "-show_format", a.file.path], capture_output=True, text=True).stdout
        self.assertNotIn("37.7749", out)

    def test_each_file_has_its_own_caption(self):
        one = SimpleUploadedFile("one.png", png_bytes("red"), content_type="image/png")
        two = SimpleUploadedFile("two.png", png_bytes("blue"), content_type="image/png")
        self.client.post(reverse("artifacts:send"), {"files": [one, two], "words": "Market day",
                                                     "captions": json.dumps(["Maria at the till", ""])})
        self.assertEqual(Artifact.objects.get(filename="one.png").words, "Market day\n\nMaria at the till")
        self.assertEqual(Artifact.objects.get(filename="two.png").words, "Market day")

    def test_caption_can_be_edited(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="old")
        self.client.post(reverse("artifacts:artifact", args=[a.pk]), {"words": "new words", "title": "", "about": ""})
        a.refresh_from_db()
        self.assertEqual(a.words, "new words")

    def test_delete_for_good_removes_file_and_story_piece(self):
        import os
        a, _ = add_file(self.org, data=png_bytes("green"), filename="a.png")
        path = a.file.path
        s = self._story(a)
        r = self.client.post(reverse("artifacts:artifact", args=[a.pk]), {"action": "delete"})
        self.assertRedirects(r, reverse("artifacts:library"), fetch_redirect_response=False)
        self.assertFalse(Artifact.objects.filter(pk=a.pk).exists())
        self.assertFalse(os.path.exists(path))
        self.assertFalse(s.blocks.exists())

    def test_delete_keeps_a_file_another_record_shares(self):
        import os
        a, _ = add_file(self.org, data=png_bytes("green"), filename="a.png")
        Artifact.objects.create(org=self.other, kind="photo", sha256=a.sha256, file=a.file.name)
        self.client.post(reverse("artifacts:library"), {"action": "delete", "ids": [a.pk]})
        self.assertFalse(Artifact.objects.filter(pk=a.pk).exists())
        self.assertTrue(os.path.exists(a.file.path))

    def test_thumbnail_is_small(self):
        buf = io.BytesIO()
        Image.new("RGB", (2000, 1500), "red").save(buf, "JPEG")
        a, _ = add_file(self.org, data=buf.getvalue(), filename="big.jpg", content_type="image/jpeg")
        r = self.client.get(a.file.url + "?w=480")
        self.assertEqual(r["Content-Type"], "image/jpeg")
        self.assertEqual(Image.open(io.BytesIO(b"".join(r.streaming_content))).size[0], 480)
        self.assertIn("?w=480", self.client.get(reverse("artifacts:library")).content.decode())

    def test_publish_asks_first(self):
        s = self._story()
        url = reverse("artifacts:story_edit", args=[s.slug])
        self.client.post(url, {"title": "S", "blocks": "[]", "action": "publish"})
        s.refresh_from_db()
        self.assertEqual(s.status, "draft")
        self.client.post(url, {"title": "S", "blocks": "[]", "action": "publish", "confirmed": "1"})
        s.refresh_from_db()
        self.assertEqual(s.status, "published")

    def test_a_piece_is_in_a_story_once(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        s = self._story()
        blocks = json.dumps([{"artifact": a.pk, "text": ""}, {"artifact": a.pk, "text": "again"}, {"artifact": a.pk}])
        self.client.post(reverse("artifacts:story_edit", args=[s.slug]), {"title": "S", "blocks": blocks},
                         HTTP_ACCEPT="application/json")
        self.assertEqual([(b.artifact_id, b.text) for b in s.blocks.all()], [(a.pk, ""), (None, "again")])

    def test_new_story_starts_empty(self):
        add_file(self.org, data=png_bytes(), filename="a.png")
        self.client.post(reverse("artifacts:stories"), {"template": "blank"})
        self.assertFalse(Story.objects.get(org=self.org).blocks.exists())

    def test_published_story_preview_embed_and_pdf(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="Opening day")
        s = self._story(a, status="published")
        self.client.logout()
        page = self.client.get(reverse("artifacts:story", args=[s.slug]))
        self.assertEqual(page["X-Frame-Options"], "DENY")
        self.assertContains(page, f'content="http://testserver{a.file.url}?w=1200"')
        self.assertContains(page, "Check this photo")
        self.assertContains(page, "Added ")   # no date taken: the day it came in, said as such
        embed = self.client.get(reverse("artifacts:story", args=[s.slug]) + "?embed=1")
        self.assertFalse(embed.has_header("X-Frame-Options"))
        self.assertNotContains(embed, 'class="sitebar"')
        pdf = self.client.get(reverse("artifacts:story_pdf", args=[s.slug]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_a_draft_is_not_embedded(self):
        s = self._story()
        self.assertEqual(self.client.get(reverse("artifacts:story", args=[s.slug]) + "?embed=1").status_code, 404)

    def test_timeline_photos_can_be_checked(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        s = self._story(a, status="published")
        s.template = "timeline"
        s.save()
        self.assertContains(self.client.get(reverse("artifacts:story", args=[s.slug])), "Check this photo")

    def test_label_merge_can_be_undone(self):
        a, _ = add_file(self.org, data=png_bytes("red"), filename="a.png")
        b, _ = add_file(self.org, data=png_bytes("blue"), filename="b.png")
        old = Tag.objects.create(org=self.org, name="hillcrest", group="part")
        into = Tag.objects.create(org=self.org, name="hillcrest site", group="part")
        a.tags.add(old)
        b.tags.add(old, into)
        self.client.post(reverse("artifacts:labels"), {"pk": old.pk, "action": "save", "name": "hillcrest site", "group": "part"})
        self.assertFalse(Tag.objects.filter(name="hillcrest").exists())
        self.client.post(reverse("artifacts:labels"), {"action": "undo"})
        back = Tag.objects.get(org=self.org, name="hillcrest")
        self.assertEqual(set(back.artifacts.values_list("pk", flat=True)), {a.pk, b.pk})
        self.assertEqual(list(into.artifacts.values_list("pk", flat=True)), [b.pk])

    def test_collection_can_be_deleted(self):
        a, _ = add_file(self.org, data=png_bytes(), filename="a.png")
        c = Collection.objects.create(org=self.org, name="C")
        c.artifacts.add(a)
        self.client.post(reverse("artifacts:collection", args=[c.pk]), {"action": "delete"})
        self.assertFalse(Collection.objects.filter(pk=c.pk).exists())
        self.assertTrue(Artifact.objects.filter(pk=a.pk).exists())

    def test_a_drive_link_that_is_not_a_folder_is_refused(self):
        with mock.patch("artifacts.spouts.requests.get") as get:
            get.return_value = mock.Mock(status_code=404, text="")
            r = self.client.post(reverse("artifacts:add_drive"), {"folder": "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr"})
        self.assertFalse(Source.objects.filter(kind=SourceKind.DRIVE).exists())
        self.assertIn("does not show a folder", [str(m) for m in r.wsgi_request._messages][0])

    def test_senders_are_shown_as_names(self):
        from .templatetags.kit import short_who
        self.assertEqual(short_who("demo-1a2b3c4d"), "You (demo)")
        self.assertEqual(short_who("https://www.org-one.example/about"), "org-one.example")
        self.assertEqual(short_who("jordan.lee@org.example"), "Jordan Lee")


class KeepDemoTests(Base):
    def setUp(self):
        super().setUp()
        self.sample_item, _ = add_file(self.org, data=png_bytes(), filename="a.png", words="sample")

    @override_settings(ACT_DEMO_ORG="o1")
    def test_start_your_own_keeps_the_demo_work(self):
        from urllib.parse import parse_qs, urlsplit
        from .models import DemoCopy
        self.client.get(reverse("artifacts:demo"))
        copy = DemoCopy.objects.get()
        guest = copy.guest
        self.client.post(reverse("artifacts:send"), {"words": "my own note"})
        r = self.client.get(reverse("artifacts:demo_leave"))
        nxt = parse_qs(urlsplit(r["Location"]).query)["next"][0]
        self.assertIn("keep=", nxt)
        newcomer = get_user_model().objects.create_user("newcomer", "new@example.org")
        self.client.force_login(newcomer)
        self.assertContains(self.client.get(nxt), "Your demo work comes with you")
        keep = parse_qs(urlsplit(nxt).query)["keep"][0]
        self.client.post(reverse("artifacts:start"), {"name": "Riverside Makers", "keep": keep})
        org = Org.objects.get(name="Riverside Makers")
        self.assertEqual(org.pk, copy.org_id)
        self.assertFalse(DemoCopy.objects.exists())
        self.assertFalse(get_user_model().objects.filter(pk=guest.pk).exists())
        note = Artifact.objects.get(org=org, words="my own note")
        self.assertEqual((note.added_by, note.sent_by), (newcomer, "new@example.org"))
        self.assertTrue(Artifact.objects.filter(org=org, words="sample").exists())


class PublishedVersionTests(Base):
    """Edits to a published story are a draft until Publish changes."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.a, _ = add_file(self.org, data=png_bytes("red"), filename="a.png", words="first piece")
        self.b, _ = add_file(self.org, data=png_bytes("blue"), filename="b.png", words="added later")
        self.s = Story.objects.create(org=self.org, title="Before", slug="st")
        StoryBlock.objects.create(story=self.s, artifact=self.a)
        self.edit = reverse("artifacts:story_edit", args=[self.s.slug])
        self.page = reverse("artifacts:story", args=[self.s.slug])

    def _post(self, title, ids, **extra):
        return self.client.post(self.edit, {"title": title, "blocks": json.dumps([{"artifact": i} for i in ids]), **extra})

    def test_edits_wait_for_publish_changes(self):
        self._post("Before", [self.a.pk], action="publish", confirmed="1")
        self._post("After", [self.a.pk, self.b.pk], action="save")
        self.s.refresh_from_db()
        self.assertTrue(self.s.has_changes)
        self.client.logout()
        reader = self.client.get(self.page)
        self.assertContains(reader, "Before")
        self.assertNotContains(reader, "added later")
        self.assertEqual(self.client.get(self.b.file.url).status_code, 404)   # not public until published
        self.assertEqual(self.client.get(self.a.file.url).status_code, 200)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.page), "Your edits are not published yet")
        self.assertContains(self.client.get(self.page + "?preview=1"), "added later")
        self._post("After", [self.a.pk, self.b.pk], action="publish", confirmed="1")
        self.client.logout()
        self.assertContains(self.client.get(self.page), "added later")
        self.assertEqual(self.client.get(self.b.file.url).status_code, 200)

    def test_a_piece_taken_out_of_the_draft_stays_until_published(self):
        self._post("Before", [self.a.pk], action="publish", confirmed="1")
        self._post("Before", [], action="save")
        self.client.logout()
        self.assertContains(self.client.get(self.page), "first piece")
        self.assertEqual(self.client.get(self.a.file.url).status_code, 200)

    @override_settings(ACT_DEMO_ORG="o1")
    def test_demo_copy_points_its_published_version_at_its_own_pieces(self):
        from .models import DemoCopy
        self._post("Before", [self.a.pk], action="publish", confirmed="1")
        self.client.logout()
        self.client.get(reverse("artifacts:demo"))
        copy = Story.objects.get(org=DemoCopy.objects.get().org)
        mine = Artifact.objects.get(org=copy.org, words="first piece")
        self.assertEqual(copy.published["blocks"], [{"artifact": mine.pk, "text": ""}])


class TeamInviteTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from campaigns.models import Org, VolunteerProfile
        self.org = Org.objects.create(slug="t-org", name="T Org")
        self.admin = User.objects.create_user("adm", "adm@x.org")
        self.new = User.objects.create_user("new", "new@x.org")
        VolunteerProfile.objects.create(user=self.admin, org=self.org, is_approver=True)

    def test_member_invite_joins_as_member_and_cannot_edit(self):
        from campaigns.models import VolunteerProfile
        from artifacts.views import invite_token
        url = reverse("artifacts:join", args=[invite_token(self.org, "member")])
        self.client.force_login(self.new)
        self.assertContains(self.client.get(url), "Join T Org")
        self.client.post(url)
        p = VolunteerProfile.objects.get(user=self.new, org=self.org)
        self.assertFalse(p.is_approver)
        self.client.post(reverse("artifacts:team"), {"action": "details", "name": "Hacked"})
        self.org.refresh_from_db()
        self.assertEqual(self.org.name, "T Org")

    def test_admin_invite_and_admin_edits_details(self):
        from campaigns.models import VolunteerProfile
        from artifacts.views import invite_token
        self.client.force_login(self.new)
        self.client.post(reverse("artifacts:join", args=[invite_token(self.org, "admin")]))
        self.assertTrue(VolunteerProfile.objects.get(user=self.new, org=self.org).is_approver)
        self.client.post(reverse("artifacts:team"), {"action": "details", "name": "New Name", "website": "x.org"})
        self.org.refresh_from_db()
        self.assertEqual((self.org.name, self.org.website), ("New Name", "https://x.org"))

    def test_bad_token_and_last_admin_kept(self):
        from campaigns.models import VolunteerProfile
        self.assertEqual(self.client.get(reverse("artifacts:join", args=["nope"])).status_code, 410)
        self.client.force_login(self.admin)
        p = VolunteerProfile.objects.get(user=self.admin, org=self.org)
        self.client.post(reverse("artifacts:team"), {"action": "role", "pk": p.pk, "role": "member"})
        p.refresh_from_db()
        self.assertTrue(p.is_approver)
        r = self.client.get(reverse("artifacts:team"))
        self.assertContains(r, "/join/")


def _pptx(pictures_by_slide, layout_picture=None):
    """A minimal .pptx: slides in the order given, each with its pictures; the second slide is
    listed first in the zip to check slide order comes from presentation.xml."""
    import zipfile
    buf = io.BytesIO()
    R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    P = "http://schemas.openxmlformats.org/presentationml/2006/main"
    PR = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(buf, "w") as z:
        ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i + 1}"/>' for i in range(len(pictures_by_slide)))
        z.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>')
        rels = "".join(f'<Relationship Id="rId{i + 1}" Type="x" Target="slides/slide{len(pictures_by_slide) - i}.xml"/>'
                       for i in range(len(pictures_by_slide)))
        z.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{PR}">{rels}</Relationships>')
        for i, pics in enumerate(pictures_by_slide):
            part = len(pictures_by_slide) - i
            z.writestr(f"ppt/slides/slide{part}.xml", "<x/>")
            r = "".join(f'<Relationship Id="p{j}" Type="image" Target="../media/{name}"/>' for j, (name, _) in enumerate(pics))
            z.writestr(f"ppt/slides/_rels/slide{part}.xml.rels", f'<Relationships xmlns="{PR}">{r}</Relationships>')
            for name, body in pics:
                z.writestr(f"ppt/media/{name}", body)
        if layout_picture:
            z.writestr("ppt/media/logo.png", layout_picture)
    return buf.getvalue()


def _png(w, h, color):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


class DeckTests(TestCase):
    def setUp(self):
        self.org = Org.objects.create(slug="deck-org", name="Deck Org")
        self.user = get_user_model().objects.create_user("d", "d@x.org")
        VolunteerProfile.objects.create(user=self.user, org=self.org, is_approver=True)

    def test_uploaded_pptx_gives_each_slide_picture_in_order(self):
        big1, big2, icon = _png(800, 600, "red"), _png(640, 480, "blue"), _png(40, 40, "green")
        data = _pptx([[("image1.png", big1), ("icon.png", icon)], [("image2.png", big2), ("image1.png", big1)]],
                     layout_picture=_png(900, 900, "black"))
        deck, created = add_file(self.org, data=data, filename="Annual review.pptx", sent_by="d@x.org")
        self.assertTrue(created)
        photos = Artifact.objects.filter(org=self.org, kind=ArtifactKind.PHOTO).order_by("pk")
        self.assertEqual([p.title for p in photos], ["Slide 1 of Annual review", "Slide 2 of Annual review"])
        self.assertEqual(photos[0].sent_by, "d@x.org")

    def test_not_a_deck_is_left_alone(self):
        add_file(self.org, data=b"PK not really", filename="broken.pptx")
        self.assertFalse(Artifact.objects.filter(org=self.org, kind=ArtifactKind.PHOTO).exists())

    def test_slides_link_is_copied(self):
        from . import deck
        data = _pptx([[("image1.png", _png(800, 600, "red"))]])
        resp = mock.Mock(status_code=200, content=data,
                         headers={"content-disposition": "attachment; filename=\"Pitch.pptx\"; filename*=UTF-8''Pitch%20deck.pptx"})
        with mock.patch("requests.get", return_value=resp):
            d = deck.copy_slides_link(self.org, "https://docs.google.com/presentation/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit",
                                      sent_by="d@x.org")
        self.assertEqual(d.filename, "Pitch deck.pptx")
        self.assertTrue(Artifact.objects.filter(org=self.org, title="Slide 1 of Pitch deck").exists())
        with mock.patch("requests.get", return_value=mock.Mock(status_code=200, content=b"<html>sign in", headers={})):
            self.assertIsNone(deck.copy_slides_link(self.org, "https://docs.google.com/presentation/d/1ZzzzzzzzzzzzzzzzzzzzzZ/edit"))
