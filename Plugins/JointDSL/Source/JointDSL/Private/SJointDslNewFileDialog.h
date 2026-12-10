//Copyright 2022~2024 DevGrain. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "JointDslLibrary.h"
#include "Widgets/SCompoundWidget.h"
#include "Widgets/Input/SComboBox.h"

class SWindow;

/**
 * "New Joint DSL File...": the package path of the new Joint manager and a template; Create writes the .jdsl file, applies it,
 * links the new Joint manager to it and saves it (UJointDslLibrary::CreateFile), then opens the file.
 */
class SJointDslNewFileDialog : public SCompoundWidget
{
public:

	SLATE_BEGIN_ARGS(SJointDslNewFileDialog) {}
		SLATE_ARGUMENT(FString, Folder)
		SLATE_ARGUMENT(TWeakPtr<SWindow>, Window)
	SLATE_END_ARGS()

	void Construct(const FArguments& InArgs);

	/** Open the dialog as a modal window. Folder: the package folder of the new asset, ex) /Game/Story. */
	static void Open(const FString& Folder);

private:

	FReply OnCreate();
	FReply OnCancel();
	FReply OnBrowse();

	FString GetFile() const;
	void SetFile(const FString& Value);
	bool CanCreate() const;

private:

	TWeakPtr<SWindow> Window;

	FString Asset;
	/** Empty: UJointDslLibrary::GetDefaultFile(Asset). */
	FString File;

	TArray<TSharedPtr<FJointDslTemplate>> Templates;
	TSharedPtr<FJointDslTemplate> SelectedTemplate;

	FText Status;
};
