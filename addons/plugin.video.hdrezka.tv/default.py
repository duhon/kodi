#!/usr/bin/python
# -*- coding: utf-8 -*-
#
# Writer (c) 2012-2025, MrStealth, dandy

import os
import re
import sys
import socket
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import XbmcHelpers
import SearchHistory as history
from Translit import Translit

import requests

import actions
import cache
import helpers
import router
from voidboost import parse_streams

common = XbmcHelpers
transliterate = Translit()

socket.setdefaulttimeout(120)

USER_AGENT = "Mozilla/5.0 (Windows NT 6.2; WOW64; rv:40.0) Gecko/20100101 Firefox/40.0"

# per-title metadata (description/ratings) is static — cache it for a week
CACHE_TTL_INFO = 7 * 24 * 3600
# how many item-info requests to run in parallel when a listing is first opened
INFO_PREFETCH_WORKERS = 6


class HdrezkaTV:
    def __init__(self):
        self.id = 'plugin.video.hdrezka.tv'
        self.addon = xbmcaddon.Addon(self.id)
        self.icon = self.addon.getAddonInfo('icon')
        self.icon_next = os.path.join(self.addon.getAddonInfo('path'), 'resources/icons/next.png')
        self.language = self.addon.getLocalizedString
        self.handle = int(sys.argv[1])

        # settings
        self.use_transliteration = self.addon.getSettingBool('use_transliteration')
        self.quality = self.addon.getSetting('quality')
        self.domain = self.addon.getSetting('domain')
        self.show_description = self.addon.getSettingBool('show_description')

        # HDRezka 301-redirects every http request to https; on a POST that redirect
        # makes requests drop the body (POST->GET), which the site rejects with
        # "Ошибка сети #1". Always talk https to avoid the body-dropping redirect.
        self.url = 'https://' + self.domain
        self.proxies = self._load_proxy_settings()
        self.session = self._load_session()
        self.cache = cache.create(self.id)

    def _load_session(self):
        session = requests.Session()
        session.headers = {
                'Host': self.domain,
                'Referer': self.domain,
                'User-Agent': USER_AGENT,
            }

        saved_cookies = self.addon.getSetting('cookies')
        if saved_cookies:
            session.cookies = helpers.load_cookies(
                self.addon.getSetting('cookies')
            )

        # reuse a previously solved Anubis auth cookie (valid for ~30 days) so the
        # PoW challenge isn't re-solved on every single request
        helpers.apply_anubis_cookies(session, self.addon.getSetting('anubis_cookies'), self.domain)

        return session

    def _load_proxy_settings(self):
        if self.addon.getSetting('use_proxy') == 'false':
            return False
        proxy_protocol = self.addon.getSetting('protocol')
        proxy_url = self.addon.getSetting('proxy_url')
        return {
            'http': proxy_protocol + '://' + proxy_url,
            'https': proxy_protocol + '://' + proxy_url
        }

    def make_response(self, method, uri, params=None, data=None, cookies=None, headers=None, **kwargs):
        url = self.url + uri
        response = self.session.request(method, url, params=params, data=data, headers=headers, cookies=cookies, **kwargs)
        if helpers.is_anubis_challenge(response.text):
            if helpers.solve_anubis(self.session, response.url, response.text):
                self.addon.setSetting('anubis_cookies', helpers.dump_anubis_cookies(self.session.cookies))
                response = self.session.request(method, url, params=params, data=data, headers=headers, cookies=cookies, **kwargs)
        return response

    def request_cdn_series(self, data, headers, attempts=3):
        # Safety net: get_cdn_series can occasionally return success=false or drop the
        # connection under load; a couple of retries smooth over such transient hiccups.
        response = {}
        for attempt in range(attempts):
            try:
                response = self.make_response('POST', "/ajax/get_cdn_series/", data=data, headers=headers).json()
                if response.get('success'):
                    return response
                reason = response.get('message')
            except Exception as ex:
                reason = repr(ex)
            helpers.log(f'get_cdn_series attempt {attempt + 1}/{attempts} failed: {reason}')
            xbmc.sleep(800)
        return response

    def main(self, action):
        params = router.parse_uri(action)
        helpers.log(f'*** main params: {params}')

        mode = params.get('mode')
        if mode == 'play':
            self.play(params.get('url'))
        elif mode == 'play_episode':
            self.play_episode(
                params.get('url'),
                params.get('post_id'),
                params.get('season_id'),
                params.get('episode_id'),
                urllib.parse.unquote_plus(params['title']),
                params.get('image'),
                params.get('idt')
            )
        elif mode == 'show':
            self.show(params.get('uri'))
        elif mode == 'index':
            self.index(params.get('uri'), params.get('page'), params.get('query_filter'))
        elif mode == 'categories':
            self.categories()
        elif mode == 'sub_categories':
            self.sub_categories(params.get('uri'))
        elif mode == 'search':
            external = 'main' if 'main' in params else None
            if not external:
                external = 'usearch' if 'usearch' in params else None
            self.search(params.get('keyword'), external)
        elif mode == 'history':
            self.history()
        elif mode == 'collections':
            self.collections(int(params.get('page', 1)))
        else:
            self.menu()

    def menu(self):
        menu_items = (
            ('search', 'FF00FF00', 30000),
            ('history', 'FF00FF00', 30008),
            ('categories', 'FF00FF00', 30003),
            ('index', 'FFDDD2CC', 30009),
            ('index_popular', 'FFDDD2CC', 30010),
            ('index_soon', 'FFDDD2CC', 30011),
            ('index_watching', 'FFDDD2CC', 30012),
        )
        for mode, color, translation_id in menu_items:
            uri = router.build_uri(mode)
            if '_' in mode:
                mode, query_filter = mode.split('_')
                uri = router.build_uri(mode, query_filter=query_filter)
            item = xbmcgui.ListItem(f'[COLOR={color}]{self.language(translation_id)}[/COLOR]')
            item.setArt({'thumb': self.icon})
            xbmcplugin.addDirectoryItem(self.handle, uri, item, True)

        xbmcplugin.setContent(self.handle, 'movies')
        xbmcplugin.endOfDirectory(self.handle, True)

    def categories(self):
        response = self.make_response('GET', '/')
        genres = common.parseDOM(response.text, "ul", attrs={"id": "topnav-menu"})

        titles = common.parseDOM(genres, "a", attrs={"class": "b-topnav__item-link"})
        links = common.parseDOM(genres, "a", attrs={"class": "b-topnav__item-link"}, ret='href')
        for i, title in enumerate(titles):
            title = common.stripTags(title)
            item_uri = router.build_uri('sub_categories', uri=links[i])
            item = xbmcgui.ListItem(title)
            item.setArt({'thumb': self.icon})
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        item_uri = router.build_uri('collections')
        item = xbmcgui.ListItem('Подборки')
        item.setArt({'thumb': self.icon})
        xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        xbmcplugin.setContent(self.handle, 'files')
        xbmcplugin.endOfDirectory(self.handle, True)

    def sub_categories(self, uri):
        response = self.make_response('GET', '/')
        genres = common.parseDOM(response.text, "ul", attrs={"class": "left"})

        titles = common.parseDOM(genres, "a")
        links = common.parseDOM(genres, "a", ret='href')

        item_uri = router.build_uri('index', uri=uri)
        item = xbmcgui.ListItem(f'[COLOR=FF00FFF0]{self.language(30007)}[/COLOR]')
        item.setArt({'thumb': self.icon})
        xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        for i, title in enumerate(titles):
            if not links[i].startswith(uri):
                continue
            item_uri = router.build_uri('index', uri=links[i])
            item = xbmcgui.ListItem(title)
            item.setArt({'thumb': self.icon})
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        xbmcplugin.setContent(self.handle, 'files')
        xbmcplugin.endOfDirectory(self.handle, True)

    def collections(self, page):
        uri = '/collections/'
        if page != 1:
            uri = f'/collections/page/{page}/'

        response = self.make_response('GET', uri)
        content = common.parseDOM(response.text, 'div', attrs={'class': 'b-content__collections_list clearfix'})
        titles = common.parseDOM(content, "a", attrs={"class": "title"})
        counts = common.parseDOM(content, 'div', attrs={"class": ".num"})
        links = common.parseDOM(content, "div", attrs={"class": "b-content__collections_item"}, ret="data-url")
        icons = common.parseDOM(content, "img", attrs={"class": "cover"}, ret="src")

        for i, name in enumerate(titles):
            item_uri = router.build_uri('index', uri=router.normalize_uri(links[i]))
            item = xbmcgui.ListItem(f'{name} [COLOR=55FFFFFF]({counts[i]})[/COLOR]')
            item.setArt({'thumb': icons[i]})
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        if not len(titles) < 32:
            item_uri = router.build_uri('collections', page=page + 1)
            item = xbmcgui.ListItem("[COLOR=orange]" + self.language(30004) + "[/COLOR]")
            item.setArt({'icon': self.icon_next})
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        xbmcplugin.setContent(self.handle, 'files')
        xbmcplugin.endOfDirectory(self.handle, True)

    def index(self, uri=None, page=None, query_filter=None):
        url = uri
        if not url:
            url = '/'
        if page:
            url += f'page/{page}/'
        if query_filter:
            url += f'?filter={query_filter}'

        response = self.make_response('GET', url)
        content = common.parseDOM(response.text, "div", attrs={"class": "b-content__inline_items"})

        items = common.parseDOM(content, "div", attrs={"class": "b-content__inline_item"})
        post_ids = common.parseDOM(content, "div", attrs={"class": "b-content__inline_item"}, ret="data-id")

        link_containers = common.parseDOM(items, "div", attrs={"class": "b-content__inline_item-link"})

        links = common.parseDOM(link_containers, "a", ret='href')
        titles = common.parseDOM(link_containers, "a")
        div_covers = common.parseDOM(items, "div", attrs={"class": "b-content__inline_item-cover"})

        country_years = common.parseDOM(link_containers, "div")

        self.prefetch_item_infos(post_ids)
        for i, name in enumerate(titles):
            info = self.get_item_additional_info(post_ids[i])
            title = helpers.built_title(name, country_years[i*2], **info)
            image = self._normalize_url(common.parseDOM(div_covers[i], "img", ret='src')[0])
            item_uri = router.build_uri('show', uri=router.normalize_uri(links[i]))
            year, country, genre = helpers.get_media_attributes(country_years[i*2])
            item = xbmcgui.ListItem(title)
            item.setArt({'thumb': image, 'icon': image})
            item.setInfo(
                type='video',
                infoLabels={
                    'title': title,
                    'genre': genre,
                    'year': year,
                    'country': country,
                    'plot': info['description'],
                    'rating': info['rating']['site']
                }
            )
            is_serial = common.parseDOM(div_covers[i], 'span', attrs={"class": "info"})
            is_folder = True
            if (self.quality != 'select') and not is_serial:
                item.setProperty('IsPlayable', 'true')
                is_folder = False
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, is_folder)

        if not len(titles) < 16:
            params = {'page': 2, 'uri': uri}
            if page:
                params['page'] = int(page) + 1
            if query_filter:
                params['query_filter'] = query_filter
            item_uri = router.build_uri('index', **params)
            item = xbmcgui.ListItem("[COLOR=orange]" + self.language(30004) + "[/COLOR]")
            item.setArt({'icon': self.icon_next})
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True)

        xbmcplugin.setContent(self.handle, 'movies')
        xbmcplugin.endOfDirectory(self.handle, True)

    def select_quality(self, streams, title, image, subtitles=None):
        for name, quality, url in streams:
            if self.quality != 'select':
                if (name == self.quality) or (int(self.quality.split('p')[0]) >= quality):
                    helpers.log(f'selected quality name: {name}')
                    self.play(url, subtitles)
                    break
            else:
                film_title = f"{title} - [COLOR=orange]{name}[/COLOR]"
                item_uri = router.build_uri('play', url=url)
                item = xbmcgui.ListItem(film_title)
                item.setArt({'icon': image})
                item.setInfo(
                    type='Video',
                    infoLabels={'title': film_title, 'overlay': xbmcgui.ICON_OVERLAY_WATCHED, 'playCount': 0}
                )
                item.setProperty('IsPlayable', 'true')
                helpers.set_item_subtitles(item, subtitles)
                xbmcplugin.addDirectoryItem(self.handle, item_uri, item, False)

    def select_translator(self, content, tv_show, post_id, url, idt, action, is_refresh=False):
        div = common.parseDOM(content, 'ul', attrs={'id': 'translators-list'})
        if not div:
            return tv_show, idt, None
        div = div[0]

        # translator id/title live on the <li> for some titles, on a nested <a> for others
        titles = common.parseDOM(div, 'li', ret='title')
        ids = common.parseDOM(div, 'li', ret='data-translator_id')
        directors = common.parseDOM(div, 'li', ret='data-director')
        if not ids:
            titles = common.parseDOM(div, 'a', ret='title')
            ids = common.parseDOM(div, 'a', ret='data-translator_id')
            directors = common.parseDOM(div, 'a', ret='data-director')

        # append flag/quality image hints (e.g. original-audio marker) to the titles
        for index, block in enumerate(common.parseDOM(div, 'li')):
            if index >= len(titles):
                break
            for img in common.parseDOM(block, 'img', ret='title'):
                titles[index] += f' ({img})'

        # the site sometimes lists every translator twice — drop repeats, keep order
        seen = set()
        unique_titles, unique_ids, unique_directors = [], [], []
        for index, translator_id in enumerate(ids):
            if translator_id in seen:
                continue
            seen.add(translator_id)
            unique_ids.append(translator_id)
            unique_titles.append(titles[index] if index < len(titles) else translator_id)
            if directors and index < len(directors):
                unique_directors.append(directors[index])
        titles, ids, directors = unique_titles, unique_ids, unique_directors

        # nothing to choose from — keep the active translator as is
        if len(ids) <= 1:
            return tv_show, idt, None

        # On a refresh (Kodi rebuilds the list after you stop playback) reuse the
        # earlier pick silently; on a fresh entry into the title always ask again.
        memo_key = f'hdrezka.translator.{url}'
        window = xbmcgui.Window(10000)
        remembered = window.getProperty(memo_key)
        if is_refresh and remembered and remembered in ids:
            index_ = ids.index(remembered)
        else:
            index_ = xbmcgui.Dialog().select(self.language(30006), titles)
            if index_ < 0:
                index_ = 0
            window.setProperty(memo_key, ids[index_])
        idt = ids[index_]

        data = {
            "id": post_id,
            "translator_id": idt,
            "action": action
        }
        if directors and index_ < len(directors):
            data['is_director'] = directors[index_]

        headers = {
            "Host": self.domain,
            "Origin": self.url,
            "Referer": url,
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest"
        }
        response = self.request_cdn_series(data, headers)

        subtitles = None
        if action == "get_movie":
            if 'url' not in response:
                helpers.log(f'select_translator get_movie fault: {response}')
                return tv_show, idt, None
            playlist = [response["url"]]
            subtitles = helpers.get_subtitles(response)
        else:
            episodes = response.get("episodes", "")
            playlist = common.parseDOM(episodes, "ul", attrs={"class": "b-simple_episodes__list clearfix"})
        return playlist, idt, subtitles

    def show(self, uri):
        # Kodi rebuilds this same directory after you stop playback — in that case the
        # current container path already equals this page, so we reuse the remembered
        # translator. When entering the series afresh (from search/menu) the container
        # is still the parent, so we ask again.
        requested_url = sys.argv[0] + (sys.argv[2] if len(sys.argv) > 2 else '')
        is_refresh = xbmc.getInfoLabel('Container.FolderPath') == requested_url

        response = self.make_response('GET', uri)

        content = common.parseDOM(response.text, "div", attrs={"class": "b-content__main"})[0]
        image = common.parseDOM(content, "img", attrs={"itemprop": "image"}, ret="src")[0]
        title = common.parseDOM(content, "h1")[0]
        post_id = common.parseDOM(response.text, "input", attrs={"id": "post_id"}, ret="value")[0]
        idt = "0"
        try:
            idt = common.parseDOM(
                content,
                "li",
                attrs={"class": "b-translator__item active"},
                ret="data-translator_id"
            )[0]
        except Exception as ex:
            helpers.log(f'fault parseDOM ex: {ex}')
            try:
                idt = response.text.split("sof.tv.initCDNSeriesEvents")[-1].split("{")[0]
                idt = idt.split(",")[1].strip()
            except Exception as ex:
                helpers.log(f'fault search CDN ex: {ex}')
        subtitles = None
        tv_show = common.parseDOM(response.text, "div", attrs={"id": "simple-episodes-tabs"})
        if tv_show:
            # offer a translator choice (a modal pops up when there is more than one)
            tv_show, idt, subtitles = self.select_translator(content, tv_show, post_id, uri, idt, "get_episodes", is_refresh)
            # HDRezka serves episode items either as <a> or <li> tags depending on the show;
            # attrs are intentionally omitted since exact-match class filtering (e.g. via the
            # xbmc.helpers parseDOM) would drop the currently active episode, whose class has
            # an extra " active" suffix.
            titles = common.parseDOM(tv_show, "a")
            ids = common.parseDOM(tv_show, "a", ret='data-id')
            seasons = common.parseDOM(tv_show, "a", ret='data-season_id')
            episodes = common.parseDOM(tv_show, "a", ret='data-episode_id')
            if not titles:
                titles = common.parseDOM(tv_show, "li")
                ids = common.parseDOM(tv_show, "li", ret='data-id')
                seasons = common.parseDOM(tv_show, "li", ret='data-season_id')
                episodes = common.parseDOM(tv_show, "li", ret='data-episode_id')

            for i, title_ in enumerate(titles):
                title_ = f"{title_} ({self.language(30005)} {seasons[i]})"
                url_episode = uri
                item_uri = router.build_uri(
                    'play_episode',
                    url=url_episode,
                    urlm=uri,
                    post_id=ids[i],
                    season_id=seasons[i],
                    episode_id=episodes[i],
                    title=title_,
                    image=image,
                    idt=idt,
                )
                item = xbmcgui.ListItem(title_)
                item.setArt({'thumb': image, 'icon': image})
                item.setInfo(type='Video', infoLabels={'title': title_})
                if self.quality != 'select':
                    item.setProperty('IsPlayable', 'true')
                xbmcplugin.addDirectoryItem(self.handle, item_uri, item, True if self.quality == 'select' else False)
        else:
            # returns the picked translator's streams, or None when nothing was picked
            # (single translator / failure). Don't key this off subtitles — a translator
            # can legitimately have no subtitles, which must not fall back to the default.
            selected, idt, subtitles = self.select_translator(response.text, None, post_id, uri, idt, "get_movie", is_refresh)
            if selected:
                streams_block = selected[0]
            else:
                # use the streams already embedded in the page for the active translator
                streams_block = re.search(r'"streams":"([^"]+)', response.text).group(1)
            links = parse_streams(streams_block)
            self.select_quality(links, title, image, subtitles)

        xbmcplugin.setContent(self.handle, 'episodes')
        xbmcplugin.endOfDirectory(self.handle, True)

    def _info_cache_key(self, post_id):
        return f'info:{self.domain}:{post_id}'

    def prefetch_item_infos(self, post_ids):
        # First open of a listing needs one info request per item; fetch the
        # uncached ones concurrently instead of serially, then store them.
        if not self.show_description:
            return
        missing = [pid for pid in dict.fromkeys(post_ids)
                   if pid and self.cache.get(self._info_cache_key(pid)) is None]
        if len(missing) < 2:
            return
        with ThreadPoolExecutor(max_workers=min(INFO_PREFETCH_WORKERS, len(missing))) as pool:
            fetched = list(pool.map(lambda pid: (pid, self._fetch_item_info(pid)), missing))
        for pid, info in fetched:
            self.cache.set(self._info_cache_key(pid), info, CACHE_TTL_INFO)

    def get_item_additional_info(self, post_id):
        if not self.show_description:
            return self._empty_item_info()
        cached = self.cache.get(self._info_cache_key(post_id))
        if cached is not None:
            return cached
        info = self._fetch_item_info(post_id)
        self.cache.set(self._info_cache_key(post_id), info, CACHE_TTL_INFO)
        return info

    @staticmethod
    def _empty_item_info():
        return {
            'rating': {'site': '', 'imdb': '', 'kp': ''},
            'age_limit': '',
            'description': ''
        }

    def _fetch_item_info(self, post_id):
        additional = self._empty_item_info()

        response = self.make_response('POST', '/engine/ajax/quick_content.php', data={
            "id": post_id,
            "is_touch": 1
        })

        try:
            additional['description'] = common.parseDOM(response.text, 'div', attrs={'class': 'b-content__bubble_text'})[0]
        except IndexError:
            helpers.log(f'fault parse description post_id: {post_id}')

        try:
            additional['age_limit'] = re.search(r'<b style="color: #333;">(\d+\+)</b>', response.text).group(1)
        except AttributeError:
            helpers.log(f'fault parse age_limit post_id: {post_id}')

        try:
            site_rating = common.parseDOM(response.text, 'div', attrs={'class': 'b-content__bubble_rating'})[0]
            additional['rating']['site'] = common.parseDOM(site_rating, 'b')[0]
        except IndexError:
            helpers.log(f'fault parse site rating post_id: {post_id}')

        try:
            imdb_rating_block = common.parseDOM(response.text, 'span', attrs={'class': 'imdb'})[0]
            imdb_rating = common.parseDOM(imdb_rating_block, 'b')[0]
            additional['rating']['imdb'] = imdb_rating
            additional['description'] = f'IMDb: {helpers.color_rating(imdb_rating)}\n{additional["description"]}'
        except IndexError:
            helpers.log(f'fault parse imdb rating post_id: {post_id}')

        try:
            kp_rating_block = common.parseDOM(response.text, 'span', attrs={'class': 'kp'})[0]
            kp_rating = common.parseDOM(kp_rating_block, 'b')[0]
            additional['rating']['kp'] = kp_rating
            additional['description'] = f' Кинопоиск: {helpers.color_rating(kp_rating)}\n{additional["description"]}'
        except IndexError:
            helpers.log(f'fault parse kp rating post_id: {post_id}')

        return additional

    def history(self):
        words = history.get_history()
        for word in reversed(words):
            uri = router.build_uri('search', keyword=word, main=1)
            item = xbmcgui.ListItem(word)
            item.setArt({'thumb': self.icon, 'icon': self.icon})
            xbmcplugin.addDirectoryItem(self.handle, uri, item, True)
        xbmcplugin.endOfDirectory(self.handle, True)

    def get_user_input(self):
        kbd = xbmc.Keyboard()
        kbd.setDefault('')
        kbd.setHeading(self.language(30000))
        kbd.doModal()
        keyword = None

        if kbd.isConfirmed():
            if self.use_transliteration:
                keyword = transliterate.rus(kbd.getText())
            else:
                keyword = kbd.getText()

            history.add_to_history(keyword)

        return keyword

    def search(self, keyword, external):
        helpers.log(f'*** search keyword: {keyword} external: {external}')

        keyword = urllib.parse.unquote_plus(keyword) if (external is not None) else self.get_user_input()
        if not keyword:
            return self.menu()

        params = {
            "do": "search",
            "subaction": "search",
            "q": str(keyword)
        }
        response = self.make_response('GET', '/search/', params=params, cookies={"dle_user_taken": '1'})

        content = common.parseDOM(response.text, "div", attrs={"class": "b-content__inline_items"})
        items = common.parseDOM(content, "div", attrs={"class": "b-content__inline_item"})
        post_ids = common.parseDOM(content, "div", attrs={"class": "b-content__inline_item"}, ret="data-id")
        link_containers = common.parseDOM(items, "div", attrs={"class": "b-content__inline_item-link"})
        links = common.parseDOM(link_containers, "a", ret='href')
        titles = common.parseDOM(link_containers, "a")
        country_years = common.parseDOM(link_containers, "div")

        self.prefetch_item_infos(post_ids)
        for i, name in enumerate(titles):
            info = self.get_item_additional_info(post_ids[i])
            title = helpers.built_title(name, country_years[i], **info)
            image = self._normalize_url(common.parseDOM(items[i], "img", ret='src')[0])
            item_uri = router.build_uri('show', uri=router.normalize_uri(links[i]))
            year, country, genre = helpers.get_media_attributes(country_years[i])
            item = xbmcgui.ListItem(title)
            item.setArt({'thumb': image, 'icon': image})
            item.setInfo(
                type='video',
                infoLabels={
                    'title': title,
                    'genre': genre,
                    'year': year,
                    'country': country,
                    'plot': info['description'],
                    'rating': info['rating']['site']
                }
            )
            is_serial = common.parseDOM(items[i], 'span', attrs={"class": "info"})
            is_folder = True
            if (self.quality != 'select') and not is_serial:
                item.setProperty('IsPlayable', 'true')
                is_folder = False
            xbmcplugin.addDirectoryItem(self.handle, item_uri, item, is_folder)

        xbmcplugin.setContent(self.handle, 'movies')
        xbmcplugin.endOfDirectory(self.handle, True)

    def play(self, url, subtitles=None):
        helpers.log(f'*** play url: {url} subtitles: {subtitles}')

        item = xbmcgui.ListItem(path=url)
        helpers.set_item_subtitles(item, subtitles)
        xbmcplugin.setResolvedUrl(self.handle, True, item)

    def play_episode(self, url, post_id, season_id, episode_id, title, image, idt):
        data = {
            "id": post_id,
            "translator_id": idt,
            "season": season_id,
            "episode": episode_id,
            "action": "get_stream"
        }
        headers = {
            "Host": self.domain,
            "Origin": self.url,
            "Referer": url,
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest"
        }
        response = self.request_cdn_series(data, headers)
        if 'url' not in response:
            helpers.log(f'fault get_stream response: {response}')
            xbmcgui.Dialog().notification(self.addon.getAddonInfo('name'), response.get('message') or self.language(30013))
            return
        data = response["url"]
        subtitles = helpers.get_subtitles(response)
        links = parse_streams(data)
        self.select_quality(links, title, image, subtitles)
        xbmcplugin.setContent(self.handle, 'episodes')
        xbmcplugin.endOfDirectory(self.handle, True)

    def _normalize_url(self, item):
        if not item.startswith("http"):
            item = self.url + item
        return item


def main():
    plugin = HdrezkaTV()

    action = sys.argv[2]
    if action == 'authorize':
        actions.authorize(plugin)
    elif action == 'external_config_update':
        actions.external_config_update(plugin)
    else:
        plugin.main(action)

if __name__ == '__main__':
    main()
