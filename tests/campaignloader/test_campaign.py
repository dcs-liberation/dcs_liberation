from game.campaignloader.campaign import Campaign
from game.campaignloader.factionrecommendation import BuiltinFactionRecommendation


def make_campaign() -> Campaign:
    campaign = object.__new__(Campaign)
    object.__setattr__(
        campaign,
        "recommended_player_faction",
        BuiltinFactionRecommendation("USA 2005"),
    )
    object.__setattr__(
        campaign,
        "recommended_enemy_faction",
        BuiltinFactionRecommendation("Russia 1990"),
    )
    return campaign


def test_recommended_factions_without_inversion() -> None:
    campaign = make_campaign()

    player, enemy = campaign.recommended_factions(False)

    assert player.name == "USA 2005"
    assert enemy.name == "Russia 1990"


def test_recommended_factions_with_inversion() -> None:
    campaign = make_campaign()

    player, enemy = campaign.recommended_factions(True)

    assert player.name == "Russia 1990"
    assert enemy.name == "USA 2005"
