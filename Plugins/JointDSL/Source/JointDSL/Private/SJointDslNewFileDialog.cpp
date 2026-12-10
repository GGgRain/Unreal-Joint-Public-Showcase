//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "SJointDslNewFileDialog.h"

#include "DesktopPlatformModule.h"
#include "Editor.h"
#include "IDesktopPlatform.h"
#include "ISourceCodeAccessModule.h"
#include "ISourceCodeAccessor.h"
#include "JointManager.h"
#include "Framework/Application/SlateApplication.h"
#include "Framework/Notifications/NotificationManager.h"
#include "HAL/PlatformProcess.h"
#include "Interfaces/IMainFrameModule.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "Widgets/SBoxPanel.h"
#include "Widgets/SWindow.h"
#include "Widgets/Input/SButton.h"
#include "Styling/AppStyle.h"
#include "Widgets/Images/SImage.h"
#include "Widgets/Input/SEditableTextBox.h"
#include "Widgets/Layout/SBox.h"
#include "Widgets/Layout/SScrollBox.h"
#include "Widgets/Notifications/SNotificationList.h"
#include "Widgets/Text/STextBlock.h"

#define LOCTEXT_NAMESPACE "SJointDslNewFileDialog"

namespace JointDslNewFileDialogHelpers
{
	FString Describe(const FJointScriptResult& Result)
	{
		FString Text = Result.Message;
		for (const FJointScriptMessage& Message : Result.Messages)
		{
			const FString Position = Message.File.IsEmpty() ? FString() : FString::Printf(TEXT("%s:%d:%d: "), *FPaths::GetCleanFilename(Message.File), Message.Line, Message.Column);
			Text += TEXT("\n") + Position + Message.Message;
		}
		return Text;
	}

	/** Open the file in the source code editor of the project, else with the application of its type. */
	void OpenFile(const FString& File)
	{
		ISourceCodeAccessor& Accessor = FModuleManager::LoadModuleChecked<ISourceCodeAccessModule>("SourceCodeAccess").GetAccessor();
		if (Accessor.CanAccessSourceCode() && Accessor.OpenFileAtLine(File, 1, 1)) return;
		FPlatformProcess::LaunchFileInDefaultExternalApplication(*File);
	}
}

void SJointDslNewFileDialog::Open(const FString& Folder)
{
	const TSharedRef<SWindow> Window = SNew(SWindow)
		.Title(LOCTEXT("Title", "New Joint DSL File"))
		.ClientSize(FVector2D(620, 320))
		.SupportsMinimize(false)
		.SupportsMaximize(false);

	Window->SetContent(SNew(SJointDslNewFileDialog).Folder(Folder).Window(Window));

	TSharedPtr<SWindow> Parent;
	if (FModuleManager::Get().IsModuleLoaded("MainFrame")) Parent = FModuleManager::LoadModuleChecked<IMainFrameModule>("MainFrame").GetParentWindow();

	FSlateApplication::Get().AddModalWindow(Window, Parent);
}

void SJointDslNewFileDialog::Construct(const FArguments& InArgs)
{
	Window = InArgs._Window;

	FString Folder = InArgs._Folder.IsEmpty() ? FString(TEXT("/Game")) : InArgs._Folder;
	Folder.RemoveFromEnd(TEXT("/"));
	Asset = Folder / TEXT("JM_NewDialogue");

	for (const FJointDslTemplate& Template : UJointDslLibrary::GetNewFileTemplates()) Templates.Add(MakeShared<FJointDslTemplate>(Template));
	if (Templates.Num() > 0) SelectedTemplate = Templates[0];

	const auto Label = [](const FText& Text)
	{
		return SNew(SBox).WidthOverride(70)[SNew(STextBlock).Text(Text)];
	};

	ChildSlot
	[
		SNew(SVerticalBox)
		+ SVerticalBox::Slot().AutoHeight().Padding(8)
		[
			SNew(STextBlock)
			.AutoWrapText(true)
			.Text(LOCTEXT("Explanation", "Writes a .jdsl file from the template, creates the Joint manager from it, links them and saves the Joint manager. Then edit the file: the editor applies every saved change."))
		]
		+ SVerticalBox::Slot().AutoHeight().Padding(8, 4)
		[
			SNew(SHorizontalBox)
			+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center).Padding(0, 0, 8, 0)[Label(LOCTEXT("AssetLabel", "Asset"))]
			+ SHorizontalBox::Slot().FillWidth(1)
			[
				SNew(SEditableTextBox)
				.Text_Lambda([this]() { return FText::FromString(Asset); })
				.OnTextChanged_Lambda([this](const FText& Text) { Asset = Text.ToString().TrimStartAndEnd(); Status = FText(); })
			]
		]
		+ SVerticalBox::Slot().AutoHeight().Padding(8, 4)
		[
			SNew(SHorizontalBox)
			+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center).Padding(0, 0, 8, 0)[Label(LOCTEXT("TemplateLabel", "Template"))]
			+ SHorizontalBox::Slot().FillWidth(1)
			[
				SNew(SComboBox<TSharedPtr<FJointDslTemplate>>)
				.OptionsSource(&Templates)
				.InitiallySelectedItem(SelectedTemplate)
				.OnGenerateWidget_Lambda([](const TSharedPtr<FJointDslTemplate>& Item)
				{
					return SNew(STextBlock).Text(FText::FromString(Item->Name)).ToolTipText(FText::FromString(Item->Description + TEXT("\n") + Item->File));
				})
				.OnSelectionChanged_Lambda([this](const TSharedPtr<FJointDslTemplate>& Item, ESelectInfo::Type) { SelectedTemplate = Item; })
				[
					SNew(STextBlock).Text_Lambda([this]()
					{
						return SelectedTemplate.IsValid()
							? FText::FromString(SelectedTemplate->Name + (SelectedTemplate->Description.IsEmpty() ? FString() : TEXT(": ") + SelectedTemplate->Description))
							: LOCTEXT("NoTemplate", "No template found (JointScripts/_dsl/_new of the project or a plugin)");
					})
				]
			]
		]
		+ SVerticalBox::Slot().AutoHeight().Padding(8, 4)
		[
			SNew(SHorizontalBox)
			+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center).Padding(0, 0, 8, 0)[Label(LOCTEXT("FileLabel", "File"))]
			+ SHorizontalBox::Slot().FillWidth(1)
			[
				SNew(SEditableTextBox)
				.Text_Lambda([this]() { return FText::FromString(GetFile()); })
				.OnTextCommitted_Lambda([this](const FText& Text, ETextCommit::Type) { SetFile(Text.ToString()); })
			]
			+ SHorizontalBox::Slot().AutoWidth().Padding(4, 0, 0, 0)
			[
				SNew(SButton)
				.ToolTipText(LOCTEXT("BrowseTooltip", "Choose where to write the .jdsl file."))
				.OnClicked(this, &SJointDslNewFileDialog::OnBrowse)
				[
					SNew(SHorizontalBox)
					+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center).Padding(0, 0, 4, 0)
					[
						SNew(SImage).Image(FAppStyle::Get().GetBrush("Icons.FolderOpen")).DesiredSizeOverride(FVector2D(16, 16))
					]
					+ SHorizontalBox::Slot().AutoWidth().VAlign(VAlign_Center)
					[
						SNew(STextBlock).Text(LOCTEXT("Browse", "Browse..."))
					]
				]
			]
		]
		+ SVerticalBox::Slot().FillHeight(1).Padding(8, 4)
		[
			SNew(SScrollBox)
			+ SScrollBox::Slot()[SNew(STextBlock).AutoWrapText(true).Text_Lambda([this]() { return Status; })]
		]
		+ SVerticalBox::Slot().AutoHeight().Padding(8)
		[
			SNew(SHorizontalBox)
			+ SHorizontalBox::Slot().FillWidth(1)
			+ SHorizontalBox::Slot().AutoWidth().Padding(4, 0)
			[
				SNew(SButton).Text(LOCTEXT("Create", "Create")).IsEnabled(this, &SJointDslNewFileDialog::CanCreate).OnClicked(this, &SJointDslNewFileDialog::OnCreate)
			]
			+ SHorizontalBox::Slot().AutoWidth().Padding(4, 0)
			[
				SNew(SButton).Text(LOCTEXT("Cancel", "Cancel")).OnClicked(this, &SJointDslNewFileDialog::OnCancel)
			]
		]
	];
}

FReply SJointDslNewFileDialog::OnCreate()
{
	using namespace JointDslNewFileDialogHelpers;

	const FJointScriptResult Result = UJointDslLibrary::CreateFile(Asset, SelectedTemplate->Name, File);

	if (!Result.bSucceeded)
	{
		Status = FText::FromString(Describe(Result));
		return FReply::Handled();
	}

	FNotificationInfo Info(FText::FromString(Result.Message));
	Info.ExpireDuration = 5.f;
	FSlateNotificationManager::Get().AddNotification(Info);

	if (GEditor && Result.Manager)
	{
		TArray<UObject*> Objects{Result.Manager};
		GEditor->SyncBrowserToObjects(Objects);
	}
	OpenFile(Result.File);

	return OnCancel();
}

FReply SJointDslNewFileDialog::OnCancel()
{
	if (const TSharedPtr<SWindow> Pinned = Window.Pin()) Pinned->RequestDestroyWindow();
	return FReply::Handled();
}

FReply SJointDslNewFileDialog::OnBrowse()
{
	IDesktopPlatform* DesktopPlatform = FDesktopPlatformModule::Get();
	if (!DesktopPlatform) return FReply::Handled();

	//The dialog is a modal window: the file dialog is its child, else it can open behind it.
	const void* ParentHandle = FSlateApplication::Get().FindBestParentWindowHandleForDialogs(AsShared());
	const FString Current = FPaths::ConvertRelativePathToFull(GetFile());

	TArray<FString> Picked;
	if (DesktopPlatform->SaveFileDialog(ParentHandle, LOCTEXT("BrowseTitle", "New Joint DSL file").ToString(), FPaths::GetPath(Current), FPaths::GetCleanFilename(Current),
		TEXT("Joint DSL files (*.jdsl)|*.jdsl"), EFileDialogFlags::None, Picked) && Picked.Num() > 0)
	{
		FString Chosen = FPaths::ConvertRelativePathToFull(Picked[0]);
		if (FPaths::GetExtension(Chosen).IsEmpty()) Chosen += TEXT(".jdsl");
		SetFile(Chosen);
	}

	return FReply::Handled();
}

void SJointDslNewFileDialog::SetFile(const FString& Value)
{
	//The default follows the asset until the user chooses another file.
	const FString Trimmed = Value.TrimStartAndEnd();
	File = FPaths::IsSamePath(Trimmed, UJointDslLibrary::GetDefaultFile(Asset)) ? FString() : Trimmed;
	Status = FText();
}

FString SJointDslNewFileDialog::GetFile() const
{
	return File.IsEmpty() ? UJointDslLibrary::GetDefaultFile(Asset) : File;
}

bool SJointDslNewFileDialog::CanCreate() const
{
	return SelectedTemplate.IsValid() && Asset.StartsWith(TEXT("/")) && !Asset.EndsWith(TEXT("/"));
}

#undef LOCTEXT_NAMESPACE
